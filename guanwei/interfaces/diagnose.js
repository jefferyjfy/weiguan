const form = document.querySelector('form');
const field = id => document.getElementById(id);
const ciSample = {
  id: '5', ci: true,
  question: '这个 CI 步骤为什么失败？请引用日志行并给出下一步建议。',
  log: ['STEP Linter', 'Checking source files',
        "src/reporting.py:7:8: F401 'datetime' imported but unused",
        'Found 1 error', 'Job exited with code 1', ''].join('\n')
};
const example = field('ci-example');
const logInput = field('log');
const serviceSample = {id: 'service', ci: false, question: field('question').defaultValue,
                       log: logInput.defaultValue};
const samples = new Map([[serviceSample.id, serviceSample], [ciSample.id, ciSample]]);
const lastByMode = new Map([[false, serviceSample], [true, ciSample]]);
let selected = serviceSample;
let pendingSubmission;

async function loadPublicExamples() {
  const group = field('public-examples');
  try {
    const response = await fetch('/examples/public');
    if (!response.ok) throw Error();
    for (const item of await response.json()) {
      const id = 'public-' + item.source;
      samples.set(id, {...item, id});
      const option = document.createElement('option');
      option.value = id;
      option.textContent = item.title;
      group.appendChild(option);
    }
    group.hidden = group.children.length === 0;
  } catch {
    field('status').textContent = '公开示例暂时无法读取，仍可使用合成示例或粘贴日志。';
  }
}
loadPublicExamples();

function syncExample() {
  const matches = logInput.value === selected.log;
  example.value = matches ? selected.id : '';
  field('sample-source').hidden = !(matches && selected.source);
  if (!field('sample-source').hidden) {
    field('source-link').href = selected.source_url;
    field('source-link').textContent = selected.source;
    field('source-lines').textContent = '原文件 L' + selected.first_line + '–L' + selected.last_line
      + '，提交后该片段从 L1 开始编号。';
  }
}
function setBusy(busy) {
  form.querySelector('button').disabled = busy;
  example.disabled = busy;
  field('ci').disabled = busy;
}
function clearResult() {
  field('preview').checked = true;
  field('result').textContent = '';
  field('status').textContent = '';
}
field('ci').onchange = () => {
  const ci = field('ci').checked;
  clearResult();
  field('ci-options').hidden = !ci;
  const next = lastByMode.get(ci);
  for (const id of ['question', 'log']) {
    const input = field(id);
    if (input.value === selected[id]) input.value = next[id];
  }
  selected = next;
  syncExample();
};
logInput.oninput = syncExample;
example.onchange = async () => {
  const id = example.value;
  clearResult();
  setBusy(true);
  logInput.readOnly = true;
  try {
    let next = samples.get(id);
    if (!next) {
      field('status').textContent = '正在读取本机示例…';
      const response = await fetch('/ci/examples/' + id);
      const data = await response.json();
      if (!response.ok) throw Error(data.detail || '示例读取失败');
      next = {...ciSample, id, log: data.log};
      samples.set(id, next);
    }
    if (field('question').value === selected.question) field('question').value = next.question;
    selected = next;
    lastByMode.set(next.ci, next);
    field('ci').checked = next.ci;
    field('ci-options').hidden = !next.ci;
    logInput.value = next.log;
    syncExample();
    field('status').textContent = '已载入示例，点击提交任务即可预览。';
  } catch (error) {
    field('status').textContent = error.message;
    logInput.oninput();
  } finally {
    field('preview').checked = true;
    logInput.readOnly = false;
    setBusy(false);
  }
};
function showResult(result) {
  if (!result.ci) return JSON.stringify(result, null, 2);
  const full = result.ci_route === 'full';
  const route = full ? '直接读全文' : '本地筛选，按需搜索';
  const calls = result.tool_calls || [];
  const counts = result.model_calls === undefined ? '' :
    ` · 调用模型 ${result.model_calls} 次 · 调用日志工具 ${calls.length} 次`;
  const summary = (result.preview ? '预览' : '诊断') + ' · ' + route + counts;
  const lines = result.ci_evidence.map(hit => {
    if (full) return 'L' + hit.line + ' ' + hit.text;
    const label = hit.score === null ? '上下文' : '候选';
    return 'L' + hit.line + ' [' + label + '] ' + hit.text;
  });
  const heading = full ? '带行号的完整日志' : '本地选出的日志行';
  const trace = calls.length ? '\n\n工具调用\n' + JSON.stringify(calls, null, 2) : '';
  return [summary, result.answer || result.notice, heading + '\n' + lines.join('\n')].join('\n\n') + trace;
}
form.onsubmit = async event => {
  event.preventDefault();
  if (example.disabled) return;
  setBusy(true);
  field('result').textContent = '';
  try {
    const body = JSON.stringify({
      question: field('question').value, log: field('log').value,
      preview: field('preview').checked, ci: field('ci').checked
    });
    if (pendingSubmission?.body !== body) {
      // Keep the key if the POST reached the server but its response was lost.
      pendingSubmission = {body, key: globalThis.crypto.randomUUID()};
    }
    const response = await fetch('/tasks', {
      method: 'POST', body,
      headers: {'Content-Type': 'application/json', 'Idempotency-Key': pendingSubmission.key}
    });
    if (response.status === 409) {
      pendingSubmission = undefined;
      throw Error('请求标识已被其他内容使用，请重新提交。');
    }
    if (!response.ok) throw Error('提交失败 HTTP ' + response.status);
    const {task_id} = await response.json();
    field('status').textContent = '任务已提交';
    const stream = new EventSource('/tasks/' + task_id + '/events');
    stream.onmessage = event => {
      const task = JSON.parse(event.data);
      field('status').textContent = task.state;
      if (['done','failed'].includes(task.state)) {
        pendingSubmission = undefined;
        field('result').textContent = showResult(task.result);
        stream.close();
        setBusy(false);
      }
    };
    stream.onerror = () => {
      field('status').textContent = '进度连接中断，任务编号 ' + task_id;
      if (stream.readyState === EventSource.CLOSED) setBusy(false);
    };
  } catch (error) {
    field('status').textContent = error.message;
    setBusy(false);
  }
};

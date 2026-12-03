const form = document.querySelector('form');
const field = id => document.getElementById(id);
const ciSample = {
  question: '这个 CI 步骤为什么失败？请引用日志行并给出下一步建议。',
  log: ['STEP Linter', 'Checking source files',
        "src/reporting.py:7:8: F401 'datetime' imported but unused",
        'Found 1 error', 'Job exited with code 1', ''].join('\n')
};
const example = field('ci-example');
const logInput = field('log');
const excerpt = ciSample.log;
let selected = '5';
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
  // Only switch examples if the user has not edited the corresponding field.
  for (const id of ['question', 'log']) {
    const input = field(id);
    if (input.value === (ci ? input.defaultValue : ciSample[id])) {
      input.value = ci ? ciSample[id] : input.defaultValue;
    }
  }
  example.value = logInput.value === ciSample.log ? selected : '';
};
logInput.oninput = () => {
  example.value = logInput.value === ciSample.log ? selected : '';
};
example.onchange = async () => {
  const id = example.value;
  clearResult();
  setBusy(true);
  logInput.readOnly = true;
  try {
    let log = excerpt;
    if (id !== '5') {
      field('status').textContent = '正在读取本机示例…';
      const response = await fetch('/ci/examples/' + id);
      const data = await response.json();
      if (!response.ok) throw Error(data.detail || '示例读取失败');
      log = data.log;
    }
    selected = id;
    logInput.value = log;
    ciSample.log = logInput.value;
    field('status').textContent = '已载入 #' + id + '，点击提交任务即可预览。';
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
  const searches = result.tool_calls || [];
  const counts = result.model_calls === undefined ? '' :
    ` · 调用模型 ${result.model_calls} 次 · 搜索 ${searches.length} 次`;
  const summary = (result.preview ? '预览' : '诊断') + ' · ' + route + counts;
  const lines = result.ci_evidence.map(hit => {
    if (full) return 'L' + hit.line + ' ' + hit.text;
    const label = hit.score === null ? '上下文' : '候选';
    return 'L' + hit.line + ' [' + label + '] ' + hit.text;
  });
  const heading = full ? '带行号的完整日志' : '本地选出的日志行';
  const trace = searches.length ? '\n\n工具调用\n' + JSON.stringify(searches, null, 2) : '';
  return [summary, result.answer || result.notice, heading + '\n' + lines.join('\n')].join('\n\n') + trace;
}
form.onsubmit = async event => {
  event.preventDefault();
  if (example.disabled) return;
  setBusy(true);
  field('result').textContent = '';
  try {
    const response = await fetch('/tasks', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({question:field('question').value,log:field('log').value,
        preview:field('preview').checked,ci:field('ci').checked})});
    if (!response.ok) throw Error('提交失败 HTTP ' + response.status);
    const {task_id} = await response.json();
    field('status').textContent = '任务已提交';
    const stream = new EventSource('/tasks/' + task_id + '/events');
    stream.onmessage = event => {
      const task = JSON.parse(event.data);
      field('status').textContent = task.state;
      if (['done','failed'].includes(task.state)) {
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

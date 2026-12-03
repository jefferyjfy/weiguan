"""Local ONNX embedding and cross-encoder models."""
from functools import lru_cache

from guanwei.config import PROJECT_ROOT

MODELS = PROJECT_ROOT / ".cache" / "models"
ENCODER = "bge-small-zh-v1.5"
RANKER = "bge-reranker-base"


@lru_cache(maxsize=2)
def model(name):
    import onnxruntime as ort
    from tokenizers import Tokenizer
    folder = MODELS / name
    tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    pad = "[PAD]" if name == ENCODER else "<pad>"
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id(pad), pad_token=pad)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    session = ort.InferenceSession(str(folder / "onnx/model_quantized.onnx"),
                                   options, providers=["CPUExecutionProvider"])
    return tokenizer, session


def infer(name, texts):
    import numpy as np
    tokenizer, session = model(name)
    fields = {"input_ids": "ids", "attention_mask": "attention_mask", "token_type_ids": "type_ids"}
    for start in range(0, len(texts), 4):
        tokens = tokenizer.encode_batch(texts[start:start+4])
        inputs = {i.name: np.asarray([getattr(t, fields[i.name]) for t in tokens], dtype=np.int64)
                  for i in session.get_inputs()}
        yield from session.run(None, inputs)[0]


def encode(texts):
    import numpy as np
    return [(v[0] / np.linalg.norm(v[0])).tolist() for v in infer(ENCODER, texts)]


def score(query, texts):
    import math
    return [1 / (1 + math.exp(-float(v[0]))) for v in infer(RANKER, [(query, t) for t in texts])]

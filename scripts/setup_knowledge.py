"""One-time download; inference and indexing never fetch models."""
from huggingface_hub import hf_hub_download
from guanwei.models.rag_models import MODELS, ENCODER, RANKER

if __name__ == "__main__":
    for name, tokenizer, weights in [
        (ENCODER, "7999e1d3359715c523056ef9478215996d62a620", "75c43b069aac4d136ba6bc1122f995fedcfd2781"),
        (RANKER, "2cfc18c9415c912f9d8155881c133215df768a70", "280bcc27a84e0b898c251e06fddb25171bd9b101"),
    ]:
        hf_hub_download("BAAI/"+name, "tokenizer.json", revision=tokenizer, local_dir=MODELS/name)
        hf_hub_download("Xenova/"+name, "onnx/model_quantized.onnx", revision=weights, local_dir=MODELS/name)

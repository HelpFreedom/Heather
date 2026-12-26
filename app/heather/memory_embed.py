"""Local multilingual E5 encoder subprocess. Each line is one JSON request or reply."""

import json
import sys
from pathlib import Path


def main() -> None:
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    root = Path(sys.argv[1])
    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(root / "model_qint8_avx512_vnni.onnx"),
                                   sess_options=options, providers=["CPUExecutionProvider"])
    inputs = {item.name for item in session.get_inputs()}
    for line in sys.stdin:
        try:
            request = json.loads(line)
            prefix = "query: " if request["query"] else "passage: "
            tokens = tokenizer.encode_batch([prefix + t for t in request["texts"]])
            data = {"input_ids": np.asarray([v.ids for v in tokens], dtype=np.int64),
                    "attention_mask": np.asarray([v.attention_mask for v in tokens], dtype=np.int64),
                    "token_type_ids": np.asarray([v.type_ids for v in tokens], dtype=np.int64)}
            hidden = session.run(None, {k: v for k, v in data.items() if k in inputs})[0]
            mask = data["attention_mask"][:, :, None]
            vectors = (hidden * mask).sum(axis=1) / mask.sum(axis=1)
            vectors /= np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-12)
            response = {"vectors": vectors.astype(np.float32).tolist()}
        except (ValueError, TypeError, KeyError, RuntimeError):
            response = {"error": "encode"}
        print(json.dumps(response, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()

"""Qwen3 reranker via the official yes/no last-logit protocol."""

import json
import sys

PREFIX = (
    '<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and '
    'the Instruct provided. Note that the answer can only be "yes" or "no".'
    '<|im_end|>\n<|im_start|>user\n'
)
SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
TASK = "Given a memory search query, identify passages directly relevant to the query."


def pair_text(query: str, document: str) -> str:
    def quote(text):
        return text.replace("<|", "< |").replace("|>", "| >")
    return f"<Instruct>: {TASK}\n<Query>: {quote(query)}\n<Document>: {quote(document)}"


def main():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    directory, backend, threads, maximum, batch = sys.argv[1:]
    maximum, batch = int(maximum), int(batch)
    torch.set_num_threads(int(threads))
    torch.set_num_interop_threads(1)
    tokenizer = AutoTokenizer.from_pretrained(directory, padding_side="left", local_files_only=True,
                                               trust_remote_code=False)
    yes, no = (tokenizer.convert_tokens_to_ids(token) for token in ("yes", "no"))
    if yes is None or no is None or yes == no or tokenizer.unk_token_id in (yes, no):
        raise RuntimeError("invalid yes/no tokenizer")
    prefix = tokenizer.encode(PREFIX, add_special_tokens=False)
    suffix = tokenizer.encode(SUFFIX, add_special_tokens=False)
    length = maximum - len(prefix) - len(suffix)
    model = AutoModelForCausalLM.from_pretrained(
        directory, torch_dtype=torch.float16 if backend == "cuda" else torch.float32,
        local_files_only=True, trust_remote_code=False, use_safetensors=True).to(backend).eval()
    for line in sys.stdin:
        try:
            payload = json.loads(line)
            query, documents = payload["query"], payload["texts"]
            scores = []
            for start in range(0, len(documents), batch):
                pairs = [pair_text(query, doc) for doc in documents[start:start + batch]]
                ids = tokenizer(pairs, add_special_tokens=False, truncation=True, max_length=length,
                                return_attention_mask=False)["input_ids"]
                inputs = tokenizer.pad({"input_ids": [prefix + seq + suffix for seq in ids]},
                                       return_tensors="pt", padding=True).to(backend)
                with torch.inference_mode():
                    logits = model(**inputs, use_cache=False).logits[:, -1, [no, yes]]
                    scores.extend(logits.float().softmax(dim=-1)[:, 1].tolist())
            reply = {"scores": scores}
        except torch.OutOfMemoryError:
            reply = {"error": "oom"}
        except (ValueError, TypeError, KeyError, RuntimeError):
            reply = {"error": "inference"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()

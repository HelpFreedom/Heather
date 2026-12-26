"""Изолированное по времени сравнение с локальной моделью CLIP."""
import json
import sys


def main():
    import torch
    from transformers import CLIPModel, CLIPProcessor
    from PIL import Image
    folder, path, prompt = json.load(sys.stdin)
    model = CLIPModel.from_pretrained(folder, local_files_only=True, use_safetensors=True).eval()
    processor = CLIPProcessor.from_pretrained(folder, local_files_only=True)
    with Image.open(path) as image, torch.inference_mode():
        batch = processor(text=[prompt], images=image.convert("RGB"), truncation=True,
                          max_length=model.config.text_config.max_position_embeddings, return_tensors="pt")
        result = model(**batch)
        print(float(torch.cosine_similarity(result.image_embeds, result.text_embeds)[0]))


if __name__ == "__main__":
    main()

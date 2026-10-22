"""Token windows preserving original Unicode text for retrieval citations."""


def split_token_windows(text, tokenizer, max_seq_length, chunk_tokens=None, overlap=0):
    if not text.strip():
        return []
    capacity = int(max_seq_length) - tokenizer.num_special_tokens_to_add(pair=False)
    limit = min(capacity, chunk_tokens) if chunk_tokens is not None else capacity
    if limit < 1:
        raise ValueError("Embedding model has no room for text tokens")
    overlap = min(max(0, overlap), limit - 1)
    encoded = tokenizer(text, add_special_tokens=False, truncation=False,
                        return_offsets_mapping=True, verbose=False)
    offsets = encoded['offset_mapping']
    output, start = [], 0
    while start < len(offsets):
        end = min(start + limit, len(offsets))
        # Retokenizing a substring can change boundary tokens. Verify its budget
        # rather than relying only on offsets from the complete document.
        while end > start:
            piece = text[offsets[start][0]:offsets[end - 1][1]]
            if len(tokenizer.encode(piece, add_special_tokens=False, verbose=False)) <= limit:
                break
            end -= 1
        if end == start:
            raise ValueError("A character exceeds the embedding token budget")
        if piece.strip():
            output.append(piece)
        if end == len(offsets):
            break
        start = max(start + 1, end - overlap)
    return output

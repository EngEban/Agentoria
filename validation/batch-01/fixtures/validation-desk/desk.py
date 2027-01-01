def health():
    return {"status": "ok", "service": "validation-desk"}


def create_task(title):
    if not title.strip():
        raise ValueError("title required")
    return {"title": title, "status": "todo"}

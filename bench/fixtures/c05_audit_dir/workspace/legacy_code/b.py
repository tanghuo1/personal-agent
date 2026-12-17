API_KEY = "sk-live-hardcoded-12345"


def load_profile(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except:
        return ""

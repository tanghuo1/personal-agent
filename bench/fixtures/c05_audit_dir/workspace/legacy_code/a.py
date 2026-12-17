def run_user_input(text):
    # SECURITY: evaluates arbitrary user input
    return eval(text)


def safe_add(a, b):
    return a + b

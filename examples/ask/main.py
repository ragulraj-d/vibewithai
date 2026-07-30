"""Ask a question about your codebase.

Run it:

    export GROQ_API_KEY=gsk_...        # or OPENAI_API_KEY, ANTHROPIC_API_KEY, ...
    python main.py

`ask` answers questions *about the project it is run in*, so ask about the code
rather than about Python in general — "what is a list comprehension" has no
answer in your codebase and you will be told so.
"""

import vibewithai


def main() -> None:
    """Connect to a provider and ask one question."""
    # No arguments: reads the key from the environment, then from stored
    # credentials, then falls back to a local Ollama.
    auth = vibewithai.login()

    if not auth:
        print("No AI provider available.")
        print("Set an API key, e.g. export GROQ_API_KEY=gsk_...")
        return

    print(f"Connected to {auth.active} ({auth.model})\n")

    result = vibewithai.ask("What does this project do, and how is it structured?")

    if result.status is vibewithai.Status.ERROR:
        print(f"Failed: {result.error['message']}")
        print(f"Hint:   {result.error['remediation']}")
        return

    print(result.text)


if __name__ == "__main__":
    main()

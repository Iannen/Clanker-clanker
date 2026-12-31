JOKES = [
    "Why do programmers prefer the dark mode? Because light attracts bugs.",
    "Why don't programmers like dinosaurs? Because they can't C++ \u2014 they only go extinct in Java.",
    "Why did the programmer quit his job? Because he didn't get arrays.",
    "How many programmers does it take to change a light bulb? None \u2014 that's a hardware problem.",
]

QUIT_WORDS = {"q", "quit", "exit"}


def list_jokes():
    for index, text in enumerate(JOKES, start=1):
        print(f"{index}. {text}")


def main():
    while True:
        list_jokes()
        choice = input(f"\nSelect a joke (1-{len(JOKES)}), or q to quit: ").strip()

        if choice.lower() in QUIT_WORDS:
            print("Bye!")
            break

        if choice.isdigit() and 1 <= int(choice) <= len(JOKES):
            print(f"\n{JOKES[int(choice) - 1]}\n")
        else:
            print(f"Not a valid choice: {choice!r}\n")

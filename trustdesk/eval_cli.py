import json

from .db import Session
from .jobs import evaluate
from .provider import provider


def main():
    with Session() as session:
        print(json.dumps(evaluate(session, provider()), indent=2))


if __name__ == "__main__":
    main()

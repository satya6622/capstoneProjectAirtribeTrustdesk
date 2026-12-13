import argparse
import json

from .benchmark import benchmark
from .db import Session
from .jobs import evaluate, evaluate_drafts
from .provider import provider


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("triage", "draft", "retrieval"), default="triage")
    args = parser.parse_args()
    evaluator = {"triage": evaluate, "draft": evaluate_drafts, "retrieval": benchmark}[args.mode]
    with Session(info={"reader": True}) as session:
        print(json.dumps(evaluator(session, provider()), indent=2))


if __name__ == "__main__":
    main()

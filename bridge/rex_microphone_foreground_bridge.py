"""Hold the local foreground lease for an Electron microphone capture."""

import sys
from contextlib import nullcontext

from rex.runtime.foreground import configured_foreground_activity


def main() -> None:
    complete = False
    activity = configured_foreground_activity()
    args = sys.argv[1:]
    observation_id = None
    if args:
        if len(args) != 2 or activity is None:
            raise SystemExit(1)
        action, observation_id = args
        if action == "--confirm":
            raise SystemExit(0 if activity.confirm_observer_complete(observation_id) else 1)
        if action != "--observe":
            raise SystemExit(1)
    lease = (
        activity.enter(
            completed=lambda: complete and observation_id is None,
            observation_id=observation_id,
        )
        if activity is not None
        else nullcontext()
    )
    with lease:
        print("ready", flush=True)
        # The parent sends a single byte only when it can confirm capture ended.
        complete = sys.stdin.buffer.read(1) == b"1"
    if observation_id is not None and activity is not None:
        raise SystemExit(
            0 if complete and activity.confirm_observer_complete(observation_id) else 1
        )


if __name__ == "__main__":
    main()

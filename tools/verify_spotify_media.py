"""Read-only by default. Explicit operations are for manual Spotify acceptance."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.agent_contracts import Execution, current_execution
from core.media_control import MediaController
from core.media_reporting import media_reply


async def main(operation, level):
    token = current_execution.set(Execution(deadline=time.monotonic()+20, max_calls=1,
        owner='spotify_acceptance', user_goal='Spotify ' + operation, input_source='gui'))
    try:
        result = await MediaController().execute(operation, level)
        print(media_reply(result))
        print(json.dumps({key: result.get(key) for key in (
            'status', 'operation', 'verified', 'attempted', 'accepted', 'focus_unchanged', 'outcome_unknown', 'reason')}, ensure_ascii=False))
        return result.get('status') == 'success'
    finally:
        current_execution.reset(token)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--operation', choices=['status', 'play', 'pause', 'next', 'previous', 'restart', 'volume'], default='status')
    parser.add_argument('--level', type=int)
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(main(args.operation, args.level)) else 1)

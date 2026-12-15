import base64
import codecs
from dataclasses import asdict
import json
import os
import re

from pydantic import SecretBytes

from app.adapters.protocols import SealedSecret
from app.core.security_guards import jail_path
from app.domains.workspaces.governance import redactor_for as redactor_for

_JENKINS_CONSOLE_NOTE = re.compile(r"\x1b\[8mha:[A-Za-z0-9+/=]+\x1b\[0m")


def strip_jenkins_console_notes(text: str) -> str:
    return _JENKINS_CONSOLE_NOTE.sub("", text)


class Journal:
    """One writer (the reconciler). Each newline commits an event and its checkpoint together."""
    def __init__(self, root, ctx, run_id):
        self.path = jail_path(root, f"{ctx.workspace_id}/journals/{run_id}.jsonl")
        self.position = 0
        self.cursor = 0
        self.raw_offset = 0
        self.pending = None
        self.done = False
        self.stages = {}
        self.errors = 0
        self.key = "journal/" + run_id

    def read(self):
        if not self.path.exists():
            return
        with self.path.open("rb") as stream:
            stream.seek(self.position)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    return
                row = json.loads(line)
                self.position = stream.tell()
                self._apply(row)
                if "event" in row:
                    yield row["event"], row["data"]

    def refresh(self):
        for _ in self.read():
            pass

    def _apply(self, row):
        if "raw_offset" in row:
            self.raw_offset = row["raw_offset"]
            self.pending = row.get("pending")
        if "errors" in row:
            self.errors = row["errors"]
        if "event" in row:
            data = row["data"]
            if data["offset"] != self.cursor + 1:
                raise ValueError("Invalid journal sequence")
            self.cursor += 1
            if row["event"] == "stage_update":
                self.stages[data["stage_key"]] = data["status"]
            self.done = row["event"] == "done"

    def append(self, event=None, data=None, **checkpoint):
        if self.done:
            return
        if event:
            checkpoint.update(event=event,data={**data,"offset":self.cursor+1})
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with self.path.open("a+b") as stream:
            # Discard only a torn, uncommitted final line after a process crash.
            stream.truncate(self.position)
            stream.write(json.dumps(checkpoint,separators=(",",":")).encode()+b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            self.position = stream.tell()
        self._apply(checkpoint)

    def logs(self, state, ctx, page, final):
        redactor = redactor_for(state,ctx)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        if self.pending:
            payload = state.secrets.open(ctx,self.key,SealedSecret(**self.pending)).get_secret_value()
            pending, suppressed, partial = json.loads(payload)
            redactor.pending = pending
            redactor.suppressed = suppressed
            decoder.setstate((base64.b64decode(partial),0))
        decoded = strip_jenkins_console_notes(decoder.decode(page.content, final=final))
        text = redactor.feed(decoded)
        if final:
            text += redactor.flush()
        partial = decoder.getstate()[0]
        sealed = None
        if redactor.pending or redactor.suppressed or partial:
            payload = json.dumps([redactor.pending,redactor.suppressed,base64.b64encode(partial).decode()])
            sealed = asdict(state.secrets.seal(ctx,self.key,SecretBytes(payload.encode())))
        if text or self.raw_offset != page.next_cursor or final and self.pending:
            self.append("log_chunk" if text else None, {"stage_key":None,"text":text},
                        raw_offset=page.next_cursor,pending=sealed)

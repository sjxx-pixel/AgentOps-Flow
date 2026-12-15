import hashlib
import json
from sqlalchemy.exc import IntegrityError
from app.core.db import one as one, page_rows as page_rows, record as record, scoped as scoped
from app.core.errors import ServiceError, conflict as conflict, invalid as invalid
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import EvalCase, EvalDataset, EvalDatasetVersion
from app.schemas.evaluations import CaseInput

LIMIT = 32 * 1024**2


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def dataset(db, ctx, identifier):
    return one(db, scoped(ctx, EvalDataset).where(EvalDataset.id == identifier))


def create(db, ctx, data):
    require_operator(ctx)
    load_project(db, ctx, str(data.project_id))
    row = EvalDataset(workspace_id=ctx.workspace_id, **data.model_dump(mode="json"))
    db.add(row)
    db.flush()
    append(db,ctx,'eval_dataset.create','eval_dataset',row.id)
    db.commit()
    return record(row)


def versions(ctx, identifier):
    return scoped(ctx, EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == identifier)


def case_rows(db, ctx, version_id):
    return db.scalars(scoped(ctx, EvalCase).where(EvalCase.dataset_version_id == version_id).order_by(EvalCase.case_key))


def case_doc(row):
    return {name: getattr(row, name) for name in CaseInput.model_fields}


def export(db, ctx, identifier, tag):
    version = one(db, versions(ctx, identifier).where(EvalDatasetVersion.version_tag == tag))
    return version, [case_doc(row) for row in case_rows(db, ctx, version.id)]


def publish(db, ctx, identifier, tag, cases):
    require_operator(ctx)
    dataset(db, ctx, identifier)
    cases = sorted(cases, key=lambda c: c["case_key"])
    if len(cases) > 10000 or len({c["case_key"] for c in cases}) != len(cases):
        raise invalid("Too many cases or duplicate case key")
    try:
        encoded = canonical(cases)
    except (ValueError,RecursionError):
        raise invalid('Dataset must contain finite, UTF-8 encodable JSON') from None
    if len(encoded) > LIMIT:
        raise ServiceError(413, "TOO_LARGE", "Dataset exceeds 32 MiB")
    sha = hashlib.sha256(encoded).hexdigest()
    query = versions(ctx, identifier).where(EvalDatasetVersion.version_tag == tag)
    existing = db.scalar(query)
    if existing is None:
        try:
            with db.begin_nested():
                row = EvalDatasetVersion(workspace_id=ctx.workspace_id, dataset_id=identifier, version_tag=tag,
                    content_sha256=sha, case_count=len(cases), critical_case_count=sum(c["is_critical"] for c in cases))
                db.add(row)
                db.flush()
                db.add_all(EvalCase(workspace_id=ctx.workspace_id, dataset_version_id=row.id, **c) for c in cases)
            return row, True
        except IntegrityError:
            existing = db.scalar(query)
            if existing is None:
                raise
    if existing.content_sha256 != sha:
        raise conflict("Version tag already identifies different content")
    return existing, False


def import_version(db, ctx, identifier, data):
    require_operator(ctx)
    cases = data.cases
    if data.jsonl is not None:
        if len(data.jsonl.encode()) > LIMIT:
            raise ServiceError(413, "TOO_LARGE", "Dataset exceeds 32 MiB")
        try:
            cases = []
            for line in data.jsonl.splitlines():
                if line.strip():
                    if len(cases) >= 10000:
                        raise ValueError('Too many cases')
                    cases.append(CaseInput.model_validate(json.loads(line,object_pairs_hook=unique_object)))
        except ValueError:
            raise invalid("Invalid JSONL case") from None
    row, created = publish(db, ctx, identifier, data.version_tag, [c.model_dump() for c in cases])
    db.commit()
    return record(row), created

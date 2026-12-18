from dataclasses import replace

import pytest

from dataforge_workbench.pipeline.resources import (
    BatchPolicy,
    CachePolicy,
    IOContract,
    ResourceSpec,
    StageSpec,
)
from dataforge_workbench.teachers import ExternalTeacherStage
from dataforge_workbench.teachers.wire import REQUEST_SCHEMA, RESPONSE_SCHEMA


def test_external_teacher_memory_hook_preserves_the_default_stage_spec():
    spec = ExternalTeacherStage(object()).spec

    assert spec == StageSpec(
        name="external_teacher",
        stage_class="dataforge.teachers.ExternalTeacherStage",
        stage_version="1",
        input=IOContract(REQUEST_SCHEMA, "1"),
        output=IOContract(RESPONSE_SCHEMA, "1"),
        resources=ResourceSpec(cpu=1.0, memory_mb=512, gpu=0, network=False),
        batch=BatchPolicy(mode="stream"),
        cache=CachePolicy(enabled=False),
        execution_kind="external",
        resumable=True,
    )


def test_external_teacher_memory_hook_changes_only_memory_reservation():
    default = ExternalTeacherStage(object()).spec
    configured = ExternalTeacherStage(object(), memory_mb=4096).spec

    assert configured == replace(
        default,
        resources=replace(default.resources, memory_mb=4096),
    )
    assert configured.stage_class == "dataforge.teachers.ExternalTeacherStage"
    assert configured.stage_version == "1"
    assert configured.resources.cpu == 1.0
    assert configured.resources.gpu == 0
    assert configured.resources.network is False


@pytest.mark.parametrize("memory_mb", [None, 0, -1, True, False, 1.5, "4096", object()])
def test_external_teacher_memory_hook_rejects_invalid_values(memory_mb):
    with pytest.raises(ValueError, match="positive integer"):
        ExternalTeacherStage(object(), memory_mb=memory_mb)

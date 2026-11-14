import base64
import os
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import text

from taskpod import vault
from taskpod.config import Settings
from taskpod.db import repo
from taskpod.db.models import User

sys.path.insert(0, os.path.dirname(__file__))

from fakes import FakeCluster, FakeGit  # noqa: E402

MASTER_KEY = base64.b64encode(b"k" * 32).decode()
CLAUDE_TOKEN = "sk-ant-oat01-" + "Z" * 60


def make_settings(**overrides) -> Settings:
    base = dict(
        database_url=os.environ.get("TASKPOD_TEST_DATABASE_URL", ""),
        master_key=MASTER_KEY,
        git_host="github.com",
        github_app_id="1",
        github_app_private_key="unused",
        allowed_repos=("acme/*",),
        runner_image="taskpod-runner:test",
        runner_image_wavework="taskpod-runner-wavework:test",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TASKPOD_TEST_DATABASE_URL")
    if not url:
        pytest.skip("TASKPOD_TEST_DATABASE_URL is not set (see tests/README.md)")
    subprocess.run(
        [sys.executable, "-m", "taskpod.cli", "migrate"], check=True,
        env={**os.environ, "TASKPOD_DATABASE_URL": url},
    )
    return url


@pytest.fixture
async def sessions(database_url):
    engine = repo.make_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE task_events, tasks, users CASCADE"))
    yield repo.make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster()


@pytest.fixture
def git() -> FakeGit:
    return FakeGit()


@pytest.fixture
async def user(sessions, cluster) -> User:
    async with sessions() as s, s.begin():
        u = User(id=uuid.uuid4(), subject="alice", display_name="Alice Example", has_token=True)
        s.add(u)
    stored = vault.encrypt(vault.load_master_key(MASTER_KEY), u.id, CLAUDE_TOKEN)
    await cluster.write_user_secret(vault.user_secret_name(u.id), stored)
    return u

"""Общая настройка тестов: отдельная база и папка регламентов во временном каталоге.

Переменные окружения выставляются до импорта app.*, потому что настройки читаются при импорте.
Тесты не обращаются ни к настоящей базе, ни к сети, ни к модели.
"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="reglament-tests-"))
os.environ["VAR_DIR"] = str(_TMP / "var")
os.environ["REGULATIONS_DIR"] = str(_TMP / "regulations")
os.environ["MAIL_MODE"] = "demo"
os.environ["QUALITY_EMAIL"] = "quality@example.test"
os.environ["QUALITY_SENDERS"] = ""
os.environ["BOT_EMAIL"] = "bot@example.test"
os.environ["LLM_BASE_URL"] = "http://llm.invalid/v1"
os.environ["LLM_MODEL"] = "test-model"
os.environ["LLM_API_KEY"] = ""
os.environ["EMBED_MODEL"] = ""
os.environ["IMAP_HOST"] = ""
os.environ["SMTP_HOST"] = ""
os.environ["VERIFY_WITH_LLM"] = "true"

import pytest  # noqa: E402


def _make_docx(path: Path, title: str, blocks: list[tuple[str, str]]) -> None:
    """blocks: ("p", текст) — обычный абзац, ("li", текст) — элемент маркированного списка."""
    from docx import Document

    document = Document()
    document.add_paragraph(title)
    for kind, text in blocks:
        if kind == "li":
            document.add_paragraph(text, style="List Bullet")
        else:
            document.add_paragraph(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))


@pytest.fixture(scope="session")
def regulations_dir() -> Path:
    directory = Path(os.environ["REGULATIONS_DIR"])
    _make_docx(directory / "Проектная деятельность Тех дирекции.docx", "Проектная деятельность", [
        ("p", "1. Первичный скоринг"),
        ("p", "1.1. TPS самостоятельно валидирует спецификацию по направлениям:"),
        ("li", "инженерная инфраструктура,"),
        ("li", "мультимедийные системы."),
        ("p", "1.5. После проведения скоринга SS привлекает Техническую дирекцию."),
        ("p", "Важно: Расчёт должен быть инициирован за 2 недели до подачи конкурса."),
        ("p", "2. Назначение руководителя проекта"),
        ("p", "2.1. Срок назначения Руководителя проекта – 1 рабочий день."),
        ("p", "2.2. При комплексных проектах TPS привлекает:"),
        ("p", "2.2.1. Комплексные проекты внутри дирекции: Архитектор + РП."),
    ])
    _make_docx(directory / "Проектная деятельность ДБРЦТ.docx", "Проектная деятельность ДБРЦТ", [
        ("p", "1. Проработка пресейла"),
        ("p", "1.5. Заявка должна быть инициирована не менее чем за 3 рабочих дня до подачи предложения Заказчику."),
        ("p", "5. Согласование расчёта"),
        ("p", "РП подключается только при отработке замечаний от согласующих."),
        ("p", "7. Инициация проекта"),
        ("p", "7.2. Руководитель отдела назначает на инициацию проекта РП не позднее 12 рабочих часов с момента запроса."),
    ])
    return directory


@pytest.fixture(scope="session")
def indexed(regulations_dir):
    from app.ingest import ingest_dir
    from app.retrieval import get_index

    documents = ingest_dir(regulations_dir)
    index = get_index()
    index.rebuild()
    return documents

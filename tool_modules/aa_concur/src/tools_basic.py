"""Concur expense automation tools.

Provides flexible, AI-assisted expense submission workflow.
Uses semantic element descriptions and adaptive retry logic.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from mcp.types import TextContent

from server.tool_registry import ToolRegistry
from server.utils import get_section_config
from tool_modules.common import PROJECT_ROOT
from tool_modules.common.errors import COMMON_ERRORS

_pypdf: Any
try:
    import pypdf as _pypdf
except ImportError:
    _pypdf = None

__project_root__ = PROJECT_ROOT

logger = logging.getLogger(__name__)

# ==================== Configuration ====================

AA_CONCUR_DIR = Path.home() / "src" / "aa-concur"
DOWNLOADS_DIR = AA_CONCUR_DIR / "downloads"
GOMO_SCRIPT = AA_CONCUR_DIR / "scripts" / "gomo_to_concur.py"
TOKEN_CACHE_PATH = Path.home() / ".cache" / "redhatter" / "auth_token"

CONCUR_ERRORS: tuple[type[Exception], ...] = (
    *COMMON_ERRORS,
    urllib.error.URLError,
    subprocess.SubprocessError,
    asyncio.TimeoutError,
)
PDF_CONCUR_ERRORS: tuple[type[Exception], ...] = (ImportError, *CONCUR_ERRORS)


def load_concur_config() -> dict[str, Any]:
    """Load concur configuration from config.json."""
    return get_section_config(
        "concur",
        {
            "gomo": {
                "url": "https://my.gomo.ie/",
                "bills_url": "https://my.gomo.ie/bills",
                "bitwarden_item": "gomo.ie",
            },
            "concur": {
                "sso_url": "https://auth.redhat.com/auth/realms/EmployeeIDP/protocol/saml/clients/concursolutions",
                "home_url": "https://us2.concursolutions.com/home",
                "expense_type": "Remote Worker Expense",
                "payment_type": "Cash",
                "max_usd_amount": 40.00,
            },
            "downloads_dir": str(DOWNLOADS_DIR),
        },
    )


# ==================== Credential Helpers ====================


def _get_bitwarden_password(item_name: str, username: str | None = None) -> tuple[str, str]:
    """Get credentials from Bitwarden CLI.

    Returns:
        Tuple of (username, password)
    """
    bw_session = os.environ.get("BW_SESSION")
    if not bw_session:
        raise RuntimeError("BW_SESSION not set. Run: export BW_SESSION=$(bw unlock --raw)")

    try:
        result = subprocess.run(
            ["bw", "list", "items", "--search", item_name],
            capture_output=True,
            text=True,
            env={**os.environ, "BW_SESSION": bw_session},
            timeout=30,
            check=False,
        )

        if result.returncode != 0:
            raise RuntimeError(f"Bitwarden search failed: {result.stderr}")

        items = json.loads(result.stdout)

        for item in items:
            if item.get("name") == item_name:
                login = item.get("login", {})
                found_user = login.get("username", "")
                found_pass = login.get("password", "")

                if username and found_user != username:
                    continue

                if found_user and found_pass:
                    return found_user, found_pass

        raise RuntimeError(f"No matching credentials found for {item_name}")

    except subprocess.TimeoutExpired:
        raise RuntimeError("Bitwarden CLI timed out") from None
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse Bitwarden response: {e}") from e


def _get_pass_password(pass_path: str) -> str:
    """Get password from GNU pass store."""
    try:
        result = subprocess.run(
            ["pass", "show", pass_path],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        if result.returncode != 0:
            raise RuntimeError(f"Pass failed: {result.stderr}")

        for line in result.stdout.splitlines():
            if line.strip():
                return line.strip()

        raise RuntimeError(f"Empty password in pass entry: {pass_path}")

    except subprocess.TimeoutExpired as e:
        raise RuntimeError("Pass command timed out") from e


def _get_redhatter_token() -> str:
    """Read the redhatter authentication token."""
    if not TOKEN_CACHE_PATH.exists():
        raise RuntimeError(f"Auth token not found at {TOKEN_CACHE_PATH}. Start the redhatter service to generate it.")

    token = TOKEN_CACHE_PATH.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"Auth token at {TOKEN_CACHE_PATH} is empty")

    return token


def _fetch_concur_credentials(token: str, headless: bool = True) -> tuple[str, str]:
    """Fetch Concur credentials from local redhatter service."""
    params = urllib.parse.urlencode({"context": "associate", "headless": str(headless).lower()})
    url = f"http://localhost:8009/get_creds?{params}"

    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = response.read().decode("utf-8")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Failed to get Concur credentials: {e}") from e

    sanitized = payload.replace('"', "").replace("\n", "").strip()
    parts = sanitized.split(",")

    if len(parts) < 2:
        raise RuntimeError(f"Invalid credential response: {sanitized!r}")

    return parts[0].strip(), parts[1].strip()


# ==================== PDF Helpers ====================


def _extract_amount_from_text(text: str) -> str | None:
    """Extract billing amount from text.

    Looks for patterns like "bill for this month € XX.XX"
    """
    match = re.search(
        r"bill\s+for\s+this\s+month\s*€\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)",
        text,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).replace(",", "")

    for match in re.finditer(r"€\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)", text):
        amount = match.group(1).replace(",", "")
        if amount != "0.00" and float(amount) > 0:
            return amount

    match = re.search(r"\b([0-9]+\.[0-9]{2})\b", text)
    if match:
        return match.group(1)

    return None


def _require_pypdf() -> Any:
    """Return the imported pypdf module or raise ImportError if unavailable."""
    if _pypdf is None:
        raise ImportError("pypdf is not installed")
    return _pypdf


def _read_amount_from_pdf(pdf_path: Path) -> str | None:
    """Read the first page of a PDF and extract its billing amount."""
    pypdf_mod = _require_pypdf()
    reader = pypdf_mod.PdfReader(str(pdf_path))
    pages = list(reader.pages)
    if not pages:
        return None
    text = pages[0].extract_text() or ""
    return _extract_amount_from_text(text)


def _extract_bill_details(pdf_path: Path) -> tuple[str, Path]:
    """Extract amount and first page from PDF.

    Returns:
        Tuple of (amount, first_page_path)
    """
    pypdf_mod = _require_pypdf()
    reader = pypdf_mod.PdfReader(str(pdf_path))
    pages = list(reader.pages)
    if not pages:
        raise RuntimeError(f"PDF has no pages: {pdf_path}")

    first_page = pages[0]
    text = first_page.extract_text() or ""

    amount = _extract_amount_from_text(text)
    if not amount:
        raise RuntimeError(f"Could not extract amount from {pdf_path}")

    first_page_path = pdf_path.with_name(f"{pdf_path.stem}_page1.pdf")
    writer = pypdf_mod.PdfWriter()
    writer.add_page(first_page)

    with first_page_path.open("wb") as handle:
        writer.write(handle)

    return amount, first_page_path


# ==================== Date Helpers ====================


def _previous_month_slug(today: date | None = None) -> str:
    """Return previous month in YYYY-MM format."""
    today = today or datetime.now().astimezone().date()
    first_of_month = today.replace(day=1)
    last_month = first_of_month - timedelta(days=1)
    return last_month.strftime("%Y-%m")


def _report_name_for_month(month_slug: str) -> str:
    """Format Concur report name from month slug."""
    year, month = map(int, month_slug.split("-"))
    month_label = date(year, month, 1).strftime("%b")
    return f"Remote Worker Expense ({month_label})"


def _today_us_date(today: date | None = None) -> str:
    """Return today's date as MM/DD/YYYY."""
    return (today or datetime.now().astimezone().date()).strftime("%m/%d/%Y")


# ==================== Async Subprocess Helper ====================


async def _run_pipenv_script(args: list[str], timeout: float) -> tuple[int, str, str]:
    """Run gomo_to_concur.py via pipenv asynchronously without blocking the event loop."""
    env = os.environ.copy()
    env["PIPENV_IGNORE_VIRTUALENVS"] = "1"
    env.pop("VIRTUAL_ENV", None)

    cmd = ["pipenv", "run", "python", str(GOMO_SCRIPT), *args]
    logger.info("Running: %s in %s", " ".join(cmd), AA_CONCUR_DIR)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(AA_CONCUR_DIR),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise

    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
    )


# ==================== Tool Implementations ====================


async def _concur_get_gomo_credentials(config: dict[str, Any]) -> list[TextContent]:
    """Get GOMO login credentials from Bitwarden or pass."""
    gomo_config = config.get("gomo", {})
    bw_item = gomo_config.get("bitwarden_item", "gomo.ie")
    pass_path = gomo_config.get("pass_path", "gomo.ie/dmz.oneill@gmail.com")

    try:
        username, _ = _get_bitwarden_password(bw_item)
        return [
            TextContent(
                type="text",
                text="✅ GOMO credentials loaded from Bitwarden\n"
                f"**Username:** {username}\n"
                f"**Password:** {'*' * 8} (loaded)",
            )
        ]
    except CONCUR_ERRORS as bw_error:
        logger.warning("Bitwarden failed: %s", bw_error)

        try:
            _get_pass_password(pass_path)
            username = pass_path.rsplit("/", maxsplit=1)[-1] if "/" in pass_path else "unknown"
            return [
                TextContent(
                    type="text",
                    text="✅ GOMO credentials loaded from pass\n"
                    f"**Username:** {username}\n"
                    f"**Password:** {'*' * 8} (loaded)",
                )
            ]
        except CONCUR_ERRORS as pass_error:
            return [
                TextContent(
                    type="text",
                    text="❌ Failed to load GOMO credentials\n\n"
                    f"**Bitwarden error:** {bw_error}\n"
                    f"**Pass error:** {pass_error}\n\n"
                    "**Fix:** Run `export BW_SESSION=$(bw unlock --raw)` or ensure pass entry exists",
                )
            ]


async def _concur_get_sso_credentials() -> list[TextContent]:
    """Get Red Hat SSO credentials for Concur from redhatter service."""
    try:
        token = _get_redhatter_token()
        username, _ = _fetch_concur_credentials(token)

        return [
            TextContent(
                type="text",
                text=f"✅ Concur SSO credentials loaded\n**Username:** {username}\n**Password:** {'*' * 8} (loaded)",
            )
        ]
    except CONCUR_ERRORS as exc:
        return [
            TextContent(
                type="text",
                text="❌ Failed to load Concur credentials\n\n"
                f"**Error:** {exc}\n\n"
                "**Fix:** Ensure redhatter service is running on localhost:8009",
            )
        ]


async def _concur_get_expense_params(config: dict[str, Any], month: str = "") -> list[TextContent]:
    """Get expense parameters for the current or specified month."""
    month_slug = month or _previous_month_slug()
    report_name = _report_name_for_month(month_slug)
    report_date = _today_us_date()

    downloads_dir = Path(config.get("downloads_dir", str(DOWNLOADS_DIR)))
    full_pdf = downloads_dir / f"{month_slug}.pdf"
    first_page_pdf = downloads_dir / f"{month_slug}_page1.pdf"

    full_exists = full_pdf.exists()
    first_exists = first_page_pdf.exists()

    amount = None
    if first_exists:
        try:
            amount = _read_amount_from_pdf(first_page_pdf)
        except PDF_CONCUR_ERRORS as exc:
            logger.debug("Could not read PDF amount: %s", exc)

    concur_cfg = config.get("concur", {})
    return [
        TextContent(
            type="text",
            text=f"## Expense Parameters for {month_slug}\n\n"
            f"**Report Name:** {report_name}\n"
            f"**Report Date:** {report_date}\n"
            f"**Month:** {month_slug}\n\n"
            "### Files\n"
            f"- **Full PDF:** `{full_pdf}` {'✅' if full_exists else '❌ not found'}\n"
            f"- **First Page:** `{first_page_pdf}` {'✅' if first_exists else '❌ not found'}\n"
            f"- **Amount:** €{amount or 'unknown'}\n\n"
            "### Concur Settings\n"
            f"- **Expense Type:** {concur_cfg.get('expense_type', 'Remote Worker Expense')}\n"
            f"- **Payment Type:** {concur_cfg.get('payment_type', 'Cash')}\n"
            f"- **Max USD:** ${concur_cfg.get('max_usd_amount', 40.00)}",
        )
    ]


async def _concur_extract_bill_amount(pdf_path: str) -> list[TextContent]:
    """Extract the billing amount from a GOMO PDF bill."""
    pdf_file = Path(pdf_path)

    if not pdf_file.exists():
        return [TextContent(type="text", text=f"❌ PDF not found: {pdf_path}")]

    try:
        amount, first_page = _extract_bill_details(pdf_file)

        return [
            TextContent(
                type="text",
                text=f"✅ Bill details extracted\n\n**Amount:** €{amount}\n**First Page:** `{first_page}`",
            )
        ]
    except PDF_CONCUR_ERRORS as exc:
        return [
            TextContent(
                type="text",
                text=f"❌ Failed to extract bill details\n\n**Error:** {exc}",
            )
        ]


async def _concur_check_receipt_status(config: dict[str, Any], month: str = "") -> list[TextContent]:
    """Check if receipt files exist for the specified month."""
    month_slug = month or _previous_month_slug()
    downloads_dir = Path(config.get("downloads_dir", str(DOWNLOADS_DIR)))

    full_pdf = downloads_dir / f"{month_slug}.pdf"
    first_page_pdf = downloads_dir / f"{month_slug}_page1.pdf"

    full_exists = full_pdf.exists()
    first_exists = first_page_pdf.exists()

    if first_exists:
        try:
            amount = _read_amount_from_pdf(first_page_pdf)
            if amount:
                return [
                    TextContent(
                        type="text",
                        text=f"✅ Receipt ready for {month_slug}\n\n"
                        f"**Amount:** €{amount}\n"
                        f"**File:** `{first_page_pdf}`\n\n"
                        "*Ready to submit expense*",
                    )
                ]
        except ImportError:
            return [
                TextContent(
                    type="text",
                    text=f"✅ Receipt file exists for {month_slug}\n\n"
                    f"**File:** `{first_page_pdf}`\n"
                    "**Amount:** *(install pypdf to extract)*\n\n"
                    "*Receipt file ready, run `uv add pypdf` for amount extraction*",
                )
            ]
        except CONCUR_ERRORS as exc:
            logger.warning("Error reading PDF: %s", exc)

    return [
        TextContent(
            type="text",
            text=f"❌ Receipt not ready for {month_slug}\n\n"
            f"**Full PDF:** {'✅' if full_exists else '❌'} `{full_pdf}`\n"
            f"**First Page:** {'✅' if first_exists else '❌'} `{first_page_pdf}`\n\n"
            "*Need to download bill from GOMO*",
        )
    ]


async def _concur_download_gomo_bill(skip_concur: bool = True, headless: bool = True) -> list[TextContent]:
    """Download the latest GOMO bill using the automation script."""
    if not GOMO_SCRIPT.exists():
        return [
            TextContent(
                type="text",
                text=f"❌ GOMO script not found at `{GOMO_SCRIPT}`\n\n"
                "Expected: `~/src/aa-concur/scripts/gomo_to_concur.py`",
            )
        ]

    args = ["--download-dir", str(DOWNLOADS_DIR)]
    if skip_concur:
        args.append("--skip-concur")
    if not headless:
        args.append("--headed")

    try:
        returncode, stdout, stderr = await _run_pipenv_script(args, timeout=300)

        if returncode == 0:
            month_slug = _previous_month_slug()
            full_pdf = DOWNLOADS_DIR / f"{month_slug}.pdf"
            first_page = DOWNLOADS_DIR / f"{month_slug}_page1.pdf"

            amount = None
            if first_page.exists():
                try:
                    amount = _read_amount_from_pdf(first_page)
                except PDF_CONCUR_ERRORS as exc:
                    logger.debug("Could not read PDF amount: %s", exc)

            return [
                TextContent(
                    type="text",
                    text="✅ GOMO bill downloaded successfully\n\n"
                    f"**Month:** {month_slug}\n"
                    f"**Amount:** €{amount or 'unknown'}\n"
                    f"**Full PDF:** `{full_pdf}`\n"
                    f"**First Page:** `{first_page}`\n\n"
                    f"```\n{stdout[-500:] if stdout else 'No output'}\n```",
                )
            ]

        return [
            TextContent(
                type="text",
                text=f"❌ GOMO download failed (exit code {returncode})\n\n"
                f"**stdout:**\n```\n{stdout[-500:] if stdout else 'None'}\n```\n\n"
                f"**stderr:**\n```\n{stderr[-500:] if stderr else 'None'}\n```",
            )
        ]

    except asyncio.TimeoutError:
        return [
            TextContent(
                type="text",
                text="❌ GOMO download timed out after 5 minutes\n\n"
                "Try running manually: `cd ~/src/aa-concur && make run-gomo`",
            )
        ]
    except CONCUR_ERRORS as exc:
        return [
            TextContent(
                type="text",
                text=f"❌ GOMO download error: {exc}\n\n"
                "Try running manually: `cd ~/src/aa-concur && make run-gomo-headless`",
            )
        ]


async def _concur_run_full_automation(headless: bool = True) -> list[TextContent]:
    """Run the full GOMO + Concur automation script."""
    if not GOMO_SCRIPT.exists():
        return [TextContent(type="text", text=f"❌ Script not found at `{GOMO_SCRIPT}`")]

    logger.info("Running full GOMO + Concur automation")

    args = ["--download-dir", str(DOWNLOADS_DIR)]
    if not headless:
        args.append("--headed")

    try:
        returncode, stdout, stderr = await _run_pipenv_script(args, timeout=600)

        if returncode == 0:
            return [
                TextContent(
                    type="text",
                    text="✅ Full automation completed successfully!\n\n"
                    f"**Output:**\n```\n{stdout[-1000:] if stdout else 'No output'}\n```",
                )
            ]

        return [
            TextContent(
                type="text",
                text=f"❌ Automation failed (exit code {returncode})\n\n"
                f"**stdout:**\n```\n{stdout[-500:] if stdout else 'None'}\n```\n\n"
                f"**stderr:**\n```\n{stderr[-500:] if stderr else 'None'}\n```",
            )
        ]

    except asyncio.TimeoutError:
        return [TextContent(type="text", text="❌ Automation timed out after 10 minutes")]
    except CONCUR_ERRORS as exc:
        return [TextContent(type="text", text=f"❌ Automation error: {exc}")]


async def _concur_cleanup_unsubmitted(headless: bool = True) -> list[TextContent]:
    """Delete all unsubmitted expense reports from Concur."""
    if not GOMO_SCRIPT.exists():
        return [TextContent(type="text", text=f"❌ Script not found at `{GOMO_SCRIPT}`")]

    logger.info("Running Concur cleanup - deleting unsubmitted expense reports")

    args = ["--cleanup"]
    if not headless:
        args.append("--headed")

    try:
        returncode, stdout, stderr = await _run_pipenv_script(args, timeout=300)

        if returncode == 0:
            output = stdout + stderr
            match = re.search(r"deleted (\d+) expense reports", output, re.IGNORECASE)
            count = match.group(1) if match else "unknown"

            return [
                TextContent(
                    type="text",
                    text="✅ Cleanup completed\n\n"
                    f"**Deleted:** {count} unsubmitted expense reports\n\n"
                    f"**Output:**\n```\n{output[-500:] if output else 'No output'}\n```",
                )
            ]

        return [
            TextContent(
                type="text",
                text=f"❌ Cleanup failed (exit code {returncode})\n\n"
                f"**stdout:**\n```\n{stdout[-500:] if stdout else 'None'}\n```\n\n"
                f"**stderr:**\n```\n{stderr[-500:] if stderr else 'None'}\n```",
            )
        ]

    except asyncio.TimeoutError:
        return [TextContent(type="text", text="❌ Cleanup timed out after 5 minutes")]
    except CONCUR_ERRORS as exc:
        return [TextContent(type="text", text=f"❌ Cleanup error: {exc}")]


async def _concur_workflow_status(config: dict[str, Any]) -> list[TextContent]:
    """Get the current status of the expense submission workflow."""
    month_slug = _previous_month_slug()
    issues: list[str] = []
    ready: list[str] = []

    gomo_config = config.get("gomo", {})
    bw_item = gomo_config.get("bitwarden_item", "gomo.ie")
    try:
        _get_bitwarden_password(bw_item)
        ready.append("✅ GOMO credentials (Bitwarden)")
    except CONCUR_ERRORS:
        try:
            pass_path = gomo_config.get("pass_path", "gomo.ie/dmz.oneill@gmail.com")
            _get_pass_password(pass_path)
            ready.append("✅ GOMO credentials (pass)")
        except CONCUR_ERRORS:
            issues.append("❌ GOMO credentials not available")

    try:
        token = _get_redhatter_token()
        _fetch_concur_credentials(token)
        ready.append("✅ Concur SSO credentials")
    except CONCUR_ERRORS as exc:
        issues.append(f"❌ Concur credentials: {exc}")

    downloads_dir = Path(config.get("downloads_dir", str(DOWNLOADS_DIR)))
    first_page_pdf = downloads_dir / f"{month_slug}_page1.pdf"

    if first_page_pdf.exists():
        try:
            amount = _read_amount_from_pdf(first_page_pdf)
            ready.append(f"✅ Receipt for {month_slug} (€{amount})")
        except PDF_CONCUR_ERRORS:
            ready.append(f"✅ Receipt file exists for {month_slug}")
    else:
        issues.append(f"❌ Receipt not downloaded for {month_slug}")

    status = "🟢 Ready" if not issues else "🟡 Issues Found"
    lines = [
        f"## Expense Workflow Status: {status}\n",
        f"**Month:** {month_slug}",
        f"**Report Name:** {_report_name_for_month(month_slug)}\n",
        "### Checklist\n",
    ]
    lines.extend(ready)
    lines.extend(issues)

    if issues:
        lines.append("\n### Next Steps\n")
        issues_text = str(issues)
        if "GOMO credentials" in issues_text:
            lines.append("1. Run: `export BW_SESSION=$(bw unlock --raw)`")
        if "Concur credentials" in issues_text:
            lines.append("2. Start redhatter service on localhost:8009")
        if "Receipt" in issues_text:
            lines.append("3. Download GOMO bill using browser automation")
    else:
        lines.append("\n### Ready to Submit\n")
        lines.append("Run: `skill_run('submit_expense')`")

    return [TextContent(type="text", text="\n".join(lines))]


# ==================== Tool Registration ====================


def register_tools(server: FastMCP) -> int:
    """Register concur tools with the MCP server."""
    registry = ToolRegistry(server)
    config = load_concur_config()

    @registry.tool()
    async def concur_get_gomo_credentials() -> list[TextContent]:
        """Get GOMO login credentials from Bitwarden or pass."""
        return await _concur_get_gomo_credentials(config)

    @registry.tool()
    async def concur_get_sso_credentials() -> list[TextContent]:
        """Get Red Hat SSO credentials for Concur from redhatter service."""
        return await _concur_get_sso_credentials()

    @registry.tool()
    async def concur_get_expense_params(month: str = "") -> list[TextContent]:
        """Get expense parameters for the current or specified month."""
        return await _concur_get_expense_params(config, month)

    @registry.tool()
    async def concur_extract_bill_amount(pdf_path: str) -> list[TextContent]:
        """Extract the billing amount from a GOMO PDF bill."""
        return await _concur_extract_bill_amount(pdf_path)

    @registry.tool()
    async def concur_check_receipt_status(month: str = "") -> list[TextContent]:
        """Check if receipt files exist for the specified month."""
        return await _concur_check_receipt_status(config, month)

    @registry.tool()
    async def concur_download_gomo_bill(skip_concur: bool = True, headless: bool = True) -> list[TextContent]:
        """Download the latest GOMO bill using the automation script."""
        return await _concur_download_gomo_bill(skip_concur=skip_concur, headless=headless)

    @registry.tool()
    async def concur_run_full_automation(headless: bool = True) -> list[TextContent]:
        """Run the full GOMO + Concur automation script."""
        return await _concur_run_full_automation(headless=headless)

    @registry.tool()
    async def concur_cleanup_unsubmitted(headless: bool = True) -> list[TextContent]:
        """Delete all unsubmitted expense reports from Concur."""
        return await _concur_cleanup_unsubmitted(headless=headless)

    @registry.tool()
    async def concur_workflow_status() -> list[TextContent]:
        """Get the current status of the expense submission workflow."""
        return await _concur_workflow_status(config)

    return registry.count

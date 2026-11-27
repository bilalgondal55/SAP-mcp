
"""SAP SuccessFactors MCP Server.

Provides:
- Existing Foundation API: get_users
- Employee Central APIs: six read-only HR tools

Authentication:
SAP_API_KEY environment variable -> HTTP APIKey header.

MCP endpoint: /mcp
Health endpoint: /health
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse

load_dotenv()

# ============================================================
# CONFIGURATION
# ============================================================

FOUNDATION_BASE_URL = os.getenv(
    "SAP_BASE_URL",
    "https://sandbox.api.sap.com/successfactorsfoundation/odata/v2"
)

EC_BASE_URL = os.getenv(
    "SAP_EC_BASE_URL",
    "https://sandbox.api.sap.com/successfactors/odata/v2"
)

PORT = int(os.getenv("PORT", "8000"))
DEFAULT_TOP = 25
MAX_TOP = 100

MAX_CHARS = int(os.getenv("MAX_RESPONSE_CHARS", "60000"))
HTTP_TIMEOUT = float(os.getenv("SF_TIMEOUT_SECONDS", "30"))

ENABLE_COMPENSATION = (
    os.getenv("ENABLE_COMPENSATION", "false").lower() == "true"
)

_MS_DATE = re.compile(r"^/Date\((-?\d+)([+-]\d+)?\)/$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_foundation_client: httpx.AsyncClient | None = None
_ec_client: httpx.AsyncClient | None = None

# ============================================================
# MCP INITIALIZATION
# ============================================================

mcp = FastMCP(
    name="SAP SuccessFactors MCP",
    instructions=(
        "Read-only SAP SuccessFactors MCP server. "
        "Provides Foundation user lookup and Employee Central tools "
        "for employee profiles, personal information, employment, "
        "positions, time off, and compensation. "
        "Use employee user IDs for employee-specific requests. "
        "Only retrieve information the caller is authorized to access. "
        "No write operations are available."
    ),
)

# ============================================================
# HTTP CLIENTS
# ============================================================

def _get_api_key() -> str:
    api_key = os.getenv("SAP_API_KEY")

    if not api_key:
        raise ToolError(
            "SAP_API_KEY environment variable is not configured."
        )

    return api_key


def _get_foundation_client() -> httpx.AsyncClient:
    global _foundation_client

    if _foundation_client is None:
        _foundation_client = httpx.AsyncClient(
            headers={
                "APIKey": _get_api_key(),
                "Accept": "application/json",
            },
            timeout=HTTP_TIMEOUT,
        )

    return _foundation_client


def _get_ec_client() -> httpx.AsyncClient:
    global _ec_client

    if _ec_client is None:
        _ec_client = httpx.AsyncClient(
            headers={
                "APIKey": _get_api_key(),
                "Accept": "application/json",
            },
            timeout=HTTP_TIMEOUT,
        )

    return _ec_client


async def _request(
    client: httpx.AsyncClient,
    base_url: str,
    entity: str,
    params: dict[str, Any] | None = None,
) -> dict:

    safe = "'(),/:"

    query = "&".join(
        f"{key}={quote(str(value), safe=safe)}"
        for key, value in (params or {}).items()
        if value is not None
    )

    url = f"{base_url.rstrip('/')}/{entity.lstrip('/')}"

    if query:
        url += f"?{query}"

    response = None

    for attempt in range(3):

        try:
            response = await client.get(url)

        except httpx.TimeoutException:
            if attempt == 2:
                raise ToolError(
                    "Request to SAP SuccessFactors timed out."
                )

            await asyncio.sleep(1.5 * (attempt + 1))
            continue

        except httpx.HTTPError as exc:
            raise ToolError(
                f"Network error calling SAP: {exc}"
            )

        if response.status_code in (429, 502, 503, 504):
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

        break

    assert response is not None

    if response.status_code >= 400:

        detail = response.text[:500]

        try:
            error = response.json().get("error", {})
            message = error.get("message", {})
            detail = (
                message.get("value", detail)
                if isinstance(message, dict)
                else str(message)
            )
        except Exception:
            pass

        hints = {
            400: "Check OData field names, filters, and parameters.",
            401: "Check SAP_API_KEY.",
            403: "API key or sandbox permissions do not allow this entity.",
            404: "Entity or record not found.",
        }

        raise ToolError(
            f"SuccessFactors error {response.status_code}. "
            f"{hints.get(response.status_code, '')} {detail}"
        )

    try:
        return response.json()
    except ValueError:
        raise ToolError("SAP returned an invalid JSON response.")


# ============================================================
# EXISTING FOUNDATION API
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True})
async def get_users(top: int = 20) -> dict:
    """Retrieve users from SAP SuccessFactors Foundation API.

    Args:
        top: Maximum number of users to retrieve.
    """

    top = max(1, min(int(top), MAX_TOP))

    data = await _request(
        _get_foundation_client(),
        FOUNDATION_BASE_URL,
        "User",
        {
            "$format": "json",
            "$top": top,
        },
    )

    return data.get("d", data)


# ============================================================
# EMPLOYEE CENTRAL ENTITY CONFIGURATION
# ============================================================

ENTITIES = {
    "employee_profile": {
        "PerPerson",
        "EmpJob",
        "EPPublicProfile",
        "Background_Education",
        "Background_OutsideWorkExperience",
        "Background_InsideWorkExperience",
        "Background_Languages",
        "Background_Certificates",
        "Background_Awards",
        "Background_Courses",
        "Background_Memberships",
    },

    "personal_information": {
        "PerPerson",
        "PerPersonal",
        "PerEmail",
        "PerPhone",
        "PerEmergencyContacts",
        "PerAddressDEFLT",
    },

    "employment_information": {
        "EmpEmployment",
        "EmpJob",
        "EmpJobRelationships",
        "EmpEmploymentTermination",
        "PersonEmpTerminationInfo",
        "EmpWorkPermit",
    },

    "position_information": {
        "Position",
        "EmpJob",
        "PositionRequisitionStatus",
    },

    "time_off": {
        "EmployeeTime",
        "EmployeeTimeAccountBalance",
        "TimeAccount",
        "TimeType",
        "TimeAccountType",
        "HolidayCalendar",
    },
}

if ENABLE_COMPENSATION:
    ENTITIES["compensation"] = {
        "EmpCompensation",
        "EmpPayCompRecurring",
        "EmpPayCompNonRecurring",
        "RecurringDeduction",
    }

ALLOWED_ENTITIES = set().union(*ENTITIES.values())


BACKGROUND_SECTIONS = {
    "education": "Background_Education",
    "outside_work_experience": "Background_OutsideWorkExperience",
    "inside_work_experience": "Background_InsideWorkExperience",
    "languages": "Background_Languages",
    "certificates": "Background_Certificates",
    "awards": "Background_Awards",
    "courses": "Background_Courses",
    "memberships": "Background_Memberships",
}


# ============================================================
# EMPLOYEE CENTRAL HELPER FUNCTIONS
# ============================================================

def _quote(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _date_literal(value: str) -> str:

    value = value.strip()

    if _DATE_ONLY.fullmatch(value):
        return f"datetime'{value}T00:00:00'"

    if re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}",
        value
    ):
        return f"datetime'{value}'"

    raise ToolError(
        f"Invalid date '{value}'. Use YYYY-MM-DD."
    )


def _and(*parts: str | None) -> str | None:

    valid = [part for part in parts if part]

    return " and ".join(
        f"({part})" if " or " in part else part
        for part in valid
    ) or None


def _clean(obj: Any) -> Any:

    if isinstance(obj, dict):

        if set(obj) == {"results"}:
            return _clean(obj["results"])

        result = {}

        for key, value in obj.items():

            if key == "__metadata" or value is None:
                continue

            if isinstance(value, dict) and "__deferred" in value:
                continue

            result[key] = _clean(value)

        return result

    if isinstance(obj, list):
        return [_clean(item) for item in obj]

    if isinstance(obj, str):

        match = _MS_DATE.match(obj)

        if match:
            try:
                return datetime.fromtimestamp(
                    int(match.group(1)) / 1000,
                    tz=timezone.utc
                ).strftime("%Y-%m-%d")

            except (OverflowError, OSError, ValueError):
                return obj

    return obj


def _finalize(data: Any) -> Any:

    serialized = json.dumps(
        data,
        ensure_ascii=False,
        default=str
    )

    if len(serialized) <= MAX_CHARS:
        return data

    return {
        "truncated": True,
        "note": (
            f"Response was {len(serialized)} characters; "
            f"limit is {MAX_CHARS}. Narrow the date range "
            "or lower the top parameter."
        ),
        "preview": serialized[:MAX_CHARS],
    }


async def _list(
    entity: str,
    *,
    filter: str | None = None,
    select: str | None = None,
    expand: str | None = None,
    orderby: str | None = None,
    top: int = DEFAULT_TOP,
    skip: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict:

    if entity not in ALLOWED_ENTITIES:
        raise ToolError(
            f"Entity '{entity}' is not enabled on this server."
        )

    top = max(1, min(int(top), MAX_TOP))

    params = {
        "$format": "json",
        "$top": top,
    }

    if skip:
        params["$skip"] = max(0, int(skip))

    if filter:
        params["$filter"] = filter

    if select:
        params["$select"] = select

    if expand:
        params["$expand"] = expand

    if orderby:
        params["$orderby"] = orderby

    if extra:
        params.update(extra)

    data = await _request(
        _get_ec_client(),
        EC_BASE_URL,
        entity,
        params
    )

    data = data.get("d", {})

    rows = data.get(
        "results",
        [data] if data else []
    )

    output = {
        "entity": entity,
        "count": len(rows),
        "results": _clean(rows),
    }

    if "__next" in data or len(rows) == top:
        output["has_more"] = True
        output["next_skip"] = skip + top

    return _finalize(output)


async def _raw(entity: str, **kwargs: Any) -> list:

    result = await _list(entity, **kwargs)

    return result.get("results", [])


# ============================================================
# TOOL 1: EMPLOYEE PROFILE
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_employee_profile(
    user_id: str,
    include_background: bool = False,
    include_public_profile: bool = False,
    background_sections: list[str] | None = None,
) -> dict:
    """Get an employee's basic profile and current job information.

    Use this tool for employee profile queries.

    By default, retrieve only basic employee and current job information.

    Set include_background=True when the user asks about:
    - Education or qualifications
    - Languages
    - Certifications
    - Awards
    - Courses
    - Memberships
    - Previous work experience

    Use background_sections to retrieve only the
    specific background categories requested.

    Set include_public_profile=True only when
    the user explicitly requests public profile information.

    Avoid retrieving optional information when
    it is not relevant to the user's question.

    Args:
        user_id: SuccessFactors employee user ID.
        include_background: Include education and other background data.
        include_public_profile: Include public profile information.
        background_sections: Optional subset of education, languages,
            certificates, awards, courses, memberships,
            outside_work_experience, inside_work_experience.
    """

    # Fetch basic employee and job information concurrently.
    person_task = _raw(
        "PerPerson",
        filter=f"personIdExternal eq {_quote(user_id)}",
        expand="personalInfoNav,emailNav,phoneNav",
    )

    job_task = _raw(
        "EmpJob",
        filter=f"userId eq {_quote(user_id)}",
        select=(
            "userId,jobTitle,jobCode,department,"
            "division,location,emplStatus,startDate,"
            "managerId,position"
        ),
    )

    person, job = await asyncio.gather(
        person_task,
        job_task
    )

    result = {
        "person": person,
        "current_job": job,
    }

    # Retrieve background information only when requested.
    if include_background:

        sections = (
            background_sections
            if background_sections is not None
            else ["education", "languages", "certificates"]
        )

        invalid = [
            section
            for section in sections
            if section not in BACKGROUND_SECTIONS
        ]

        if invalid:
            raise ToolError(
                f"Unknown background sections: {invalid}"
            )

        if sections:
            values = await asyncio.gather(*[
                _raw(
                    BACKGROUND_SECTIONS[section],
                    filter=f"userId eq {_quote(user_id)}",
                )
                for section in sections
            ])

            result["background"] = dict(
                zip(sections, values)
            )

    # Retrieve public profile only when requested.
    if include_public_profile:
        result["public_profile"] = await _list(
            "EPPublicProfile",
            filter=f"userId eq {_quote(user_id)}",
        )

    return _finalize(result)


# ============================================================
# TOOL 2: PERSONAL INFORMATION
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_personal_information(
    person_id_external: str,
    include_history: bool = False,
) -> dict:
    """Get employee personal details, email, phone, emergency contacts,
    and home addresses.

    Args:
        person_id_external: Employee person ID.
        include_history: Include historical effective-dated records.
    """

    person_filter = (
        f"personIdExternal eq {_quote(person_id_external)}"
    )

    personal_extra = (
        {
            "fromDate": "1900-01-01",
            "toDate": "9999-12-31",
        }
        if include_history else None
    )

    personal, person, emails, phones, emergency, addresses = (
        await asyncio.gather(

            _list(
                "PerPersonal",
                filter=person_filter,
                extra=personal_extra,
            ),

            _list(
                "PerPerson",
                filter=person_filter,
            ),

            _list(
                "PerEmail",
                filter=person_filter,
            ),

            _list(
                "PerPhone",
                filter=person_filter,
            ),

            _list(
                "PerEmergencyContacts",
                filter=person_filter,
            ),

            _list(
                "PerAddressDEFLT",
                filter=person_filter,
            ),
        )
    )

    return _finalize({
        "personal_information": personal,
        "person": person,
        "emails": emails,
        "phones": phones,
        "emergency_contacts": emergency,
        "home_addresses": addresses,
    })


# ============================================================
# TOOL 3: EMPLOYMENT INFORMATION
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_employment_information(
    user_id: str,
    action: str = "summary",
    as_of_date: str | None = None,
    manager_user_id: str | None = None,
    department: str | None = None,
    top: int = 50,
    skip: int = 0,
) -> dict:
    """Get employment information.

    Actions:
    summary, current_job, job_history, relationships,
    direct_reports, department, termination, work_permits.

    Args:
        user_id: Employee user ID.
        action: Employment operation.
        as_of_date: Optional YYYY-MM-DD date.
        manager_user_id: Manager ID for direct reports.
        department: Department code.
        top: Maximum records.
        skip: Pagination offset.
    """

    filt = f"userId eq {_quote(user_id)}"

    if action == "summary":

        return await _list(
            "EmpEmployment",
            filter=f"personIdExternal eq {_quote(user_id)}",
            expand="jobInfoNav",
        )

    if action == "current_job":

        extra = (
            {"asOfDate": as_of_date}
            if as_of_date else None
        )

        return await _list(
            "EmpJob",
            filter=filt,
            extra=extra,
        )

    if action == "job_history":

        return await _list(
            "EmpJob",
            filter=filt,
            orderby="startDate desc",
            top=top,
            skip=skip,
            extra={
                "fromDate": "1900-01-01",
                "toDate": "9999-12-31",
            },
        )

    if action == "relationships":

        return await _list(
            "EmpJobRelationships",
            filter=filt,
        )

    if action == "direct_reports":

        manager = manager_user_id or user_id

        return await _list(
            "EmpJob",
            filter=f"managerId eq {_quote(manager)}",
            select=(
                "userId,jobTitle,jobCode,department,"
                "division,location,emplStatus,startDate,position"
            ),
            top=top,
        )

    if action == "department":

        if not department:
            raise ToolError(
                "department is required for department action."
            )

        return await _list(
            "EmpJob",
            filter=f"department eq {_quote(department)}",
            top=top,
            skip=skip,
            select=(
                "userId,jobTitle,jobCode,location,"
                "managerId,emplStatus,startDate"
            ),
        )

    if action == "termination":

        summary, records = await asyncio.gather(

            _list(
                "PersonEmpTerminationInfo",
                filter=f"personIdExternal eq {_quote(user_id)}",
            ),

            _list(
                "EmpEmploymentTermination",
                filter=f"personIdExternal eq {_quote(user_id)}",
            ),
        )

        return _finalize({
            "summary": summary,
            "termination_records": records,
        })

    if action == "work_permits":

        return await _list(
            "EmpWorkPermit",
            filter=filt,
        )

    raise ToolError(
        "Invalid action. Choose summary, current_job, job_history, "
        "relationships, direct_reports, department, termination, "
        "or work_permits."
    )


# ============================================================
# TOOL 4: POSITION INFORMATION
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_position_information(
    action: str = "search",
    position_code: str | None = None,
    department: str | None = None,
    location: str | None = None,
    job_code: str | None = None,
    title_contains: str | None = None,
    vacant_only: bool = False,
    active_only: bool = True,
    parent_position_code: str | None = None,
    top: int = 50,
    skip: int = 0,
) -> dict:
    """Get or search organizational positions.

    Actions: get, search, vacant, child_positions, requisition_status.
    """

    if action == "get":

        if not position_code:
            raise ToolError(
                "position_code is required."
            )

        position, holders = await asyncio.gather(

            _list(
                "Position",
                filter=f"code eq {_quote(position_code)}",
            ),

            _list(
                "EmpJob",
                filter=f"position eq {_quote(position_code)}",
                select="userId,jobTitle,emplStatus,startDate",
            ),
        )

        return _finalize({
            "position": position,
            "incumbents": holders,
        })

    if action in ("search", "vacant"):

        parts = []

        if department:
            parts.append(
                f"department eq {_quote(department)}"
            )

        if location:
            parts.append(
                f"location eq {_quote(location)}"
            )

        if job_code:
            parts.append(
                f"jobCode eq {_quote(job_code)}"
            )

        if title_contains:
            parts.append(
                f"substringof({_quote(title_contains)},positionTitle)"
            )

        if vacant_only or action == "vacant":
            parts.append("vacant eq true")

        if active_only:
            parts.append("effectiveStatus eq 'A'")

        return await _list(
            "Position",
            filter=_and(*parts),
            top=top,
            skip=skip,
        )

    if action == "child_positions":

        if not parent_position_code:
            raise ToolError(
                "parent_position_code is required."
            )

        return await _list(
            "Position",
            filter=(
                f"parentPosition/code eq "
                f"{_quote(parent_position_code)}"
            ),
            top=top,
            skip=skip,
        )

    if action == "requisition_status":

        return await _list(
            "PositionRequisitionStatus",
            top=top,
            skip=skip,
        )

    raise ToolError(
        "Invalid action. Choose get, search, vacant, "
        "child_positions, or requisition_status."
    )


# ============================================================
# TOOL 5: TIME OFF INFORMATION
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_time_off_information(
    action: str = "requests",
    user_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    status: str | None = None,
    time_type: str | None = None,
    as_of_date: str | None = None,
    time_account_type: str | None = None,
    include_closed: bool = False,
    top: int = 50,
    skip: int = 0,
) -> dict:
    """Retrieve leave requests, balances, time accounts,
    time types, account types, and holiday calendars.

    Actions:
    requests, pending_requests, balances, accounts,
    time_types, account_types, holiday_calendars.
    """

    if action in ("requests", "pending_requests"):

        parts = []

        if user_id:
            parts.append(
                f"userId eq {_quote(user_id)}"
            )

        if from_date:
            parts.append(
                f"startDate ge {_date_literal(from_date)}"
            )

        if to_date:
            parts.append(
                f"startDate le {_date_literal(to_date)}"
            )

        actual_status = (
            "PENDING"
            if action == "pending_requests"
            else status
        )

        if actual_status:
            parts.append(
                f"approvalStatus eq {_quote(actual_status.upper())}"
            )

        if time_type:
            parts.append(
                f"timeType eq {_quote(time_type)}"
            )

        return await _list(
            "EmployeeTime",
            filter=_and(*parts),
            expand="timeTypeNav",
            orderby="startDate desc",
            top=top,
            skip=skip,
        )

    if action == "balances":

        if not user_id:
            raise ToolError(
                "user_id is required for balances."
            )

        filt = _and(
            f"userId eq {_quote(user_id)}",
            (
                f"timeAccountType eq {_quote(time_account_type)}"
                if time_account_type else None
            ),
        )

        extra = (
            {"asOfDate": as_of_date}
            if as_of_date and _DATE_ONLY.fullmatch(as_of_date)
            else None
        )

        if as_of_date and not extra:
            raise ToolError(
                "as_of_date must be YYYY-MM-DD."
            )

        return await _list(
            "EmployeeTimeAccountBalance",
            filter=filt,
            extra=extra,
            top=top,
            skip=skip,
        )

    if action == "accounts":

        if not user_id:
            raise ToolError(
                "user_id is required for accounts."
            )

        filt = _and(
            f"userId eq {_quote(user_id)}",
            (
                None
                if include_closed
                else "accountClosed eq false"
            ),
        )

        return await _list(
            "TimeAccount",
            filter=filt,
            top=top,
            skip=skip,
        )

    if action == "time_types":

        return await _list(
            "TimeType",
            top=top,
            skip=skip,
        )

    if action == "account_types":

        return await _list(
            "TimeAccountType",
            top=top,
            skip=skip,
        )

    if action == "holiday_calendars":

        return await _list(
            "HolidayCalendar",
            top=top,
            skip=skip,
        )

    raise ToolError(
        "Invalid action. Choose requests, pending_requests, "
        "balances, accounts, time_types, account_types, "
        "or holiday_calendars."
    )


# ============================================================
# TOOL 6: COMPENSATION INFORMATION
# ============================================================

@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_compensation_information(
    user_id: str,
    action: str = "summary",
    as_of_date: str | None = None,
    include_history: bool = False,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict:
    """Retrieve employee compensation information.

    Actions:
    summary, recurring_pay, non_recurring_pay,
    recurring_deductions.

    Requires ENABLE_COMPENSATION=true.
    """

    if not ENABLE_COMPENSATION:

        return {
            "enabled": False,
            "message": (
                "Compensation access is disabled. "
                "Set ENABLE_COMPENSATION=true to enable it."
            ),
        }

    history = (
        {
            "fromDate": "1900-01-01",
            "toDate": "9999-12-31",
        }
        if include_history else None
    )

    if as_of_date:

        if not _DATE_ONLY.fullmatch(as_of_date):
            raise ToolError(
                "as_of_date must be YYYY-MM-DD."
            )

        history = {
            "asOfDate": as_of_date,
        }

    filt = f"userId eq {_quote(user_id)}"

    if action == "summary":

        return await _list(
            "EmpCompensation",
            filter=filt,
            expand="empPayCompRecurringNav",
            extra=history,
        )

    if action == "recurring_pay":

        return await _list(
            "EmpPayCompRecurring",
            filter=filt,
            extra=history,
        )

    if action == "non_recurring_pay":

        parts = [filt]

        if from_date:
            parts.append(
                f"payDate ge {_date_literal(from_date)}"
            )

        if to_date:
            parts.append(
                f"payDate le {_date_literal(to_date)}"
            )

        return await _list(
            "EmpPayCompNonRecurring",
            filter=_and(*parts),
            orderby="payDate desc",
        )

    if action == "recurring_deductions":

        return await _list(
            "RecurringDeduction",
            filter=filt,
        )

    raise ToolError(
        "Invalid action. Choose summary, recurring_pay, "
        "non_recurring_pay, or recurring_deductions."
    )


# ============================================================
# HEALTH CHECK
# ============================================================

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:

    return JSONResponse({
        "status": "ok",
        "server": "SAP SuccessFactors MCP",
        "tools": 7,
    })


# ============================================================
# CLEANUP
# ============================================================

async def _close_clients() -> None:

    global _foundation_client, _ec_client

    if _foundation_client is not None:
        await _foundation_client.aclose()
        _foundation_client = None

    if _ec_client is not None:
        await _ec_client.aclose()
        _ec_client = None


# ============================================================
# START SERVER
# ============================================================

def main() -> None:

    app = mcp.http_app(path="/mcp")

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()

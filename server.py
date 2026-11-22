
import os
from fastmcp import FastMCP
from sap_client import call_sap_api

# Initialize MCP server
mcp = FastMCP("SAP SuccessFactors MCP")


@mcp.tool()
async def get_users(top: int = 20) -> dict:
    """
    Retrieve selected user information
    from SAP SuccessFactors.

    Args:
        top: Maximum number of users to retrieve.
    """

    if not 1 <= top <= 100:
        raise ValueError("top must be between 1 and 100")

    result = await call_sap_api(
        endpoint="User",
        params={
            "$top": top,
            "$select": (
                "userId,"
                "firstName,"
                "lastName,"
                "displayName,"
                "email,"
                "department,"
                "division,"
                "jobTitle,"
                "status,"
                "location"
            )
        }
    )

    users = result.get("d", {}).get("results", [])

    return {
        "total_records": len(users),
        "users": users
    }


# Start HTTP server for cloud deployment
if __name__ == "__main__":
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8000))
    )

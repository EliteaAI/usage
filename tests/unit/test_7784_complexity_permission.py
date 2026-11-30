"""#7784: Complexity is for project admins and editors; viewers (who hold the Analytics permission) are denied."""

import ast
import pathlib

from usage.methods import _complexity_analytics as ca

API_DIR = pathlib.Path(__file__).resolve().parents[2] / "api" / "v2"
ENDPOINTS = ("analytics_complexity.py", "analytics_complexity_detail.py")


def check_api_calls(source):
    """The literal-free parts of every @auth.decorators.check_api({...}) argument: (permissions source, roles)."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "check_api":
            arg = node.args[0]
            fields = {ast.literal_eval(k): v for k, v in zip(arg.keys, arg.values)}
            roles = list(fields["recommended_roles"].values)[0]
            found.append((ast.unparse(fields["permissions"]), {
                ast.literal_eval(k): ast.literal_eval(v) for k, v in zip(roles.keys, roles.values)
            }))
    return found


def test_complexity_has_its_own_permission():
    assert ca.COMPLEXITY_VIEW_PERMISSION == "models.monitoring.complexity.view"


def test_endpoints_require_it_and_deny_viewers():
    for name in ENDPOINTS:
        calls = check_api_calls((API_DIR / name).read_text())
        assert calls, name
        for permissions, roles in calls:
            assert permissions == "[ca.COMPLEXITY_VIEW_PERMISSION]", name
            assert roles == {"admin": True, "editor": True, "viewer": False}, name

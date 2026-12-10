"""Local stand-in for APIFabric's POST /access_token. Development only.

Accepts admin@demo.test / demo123 (Mode 1) and returns two companies; the first maps to the
fixture data in the Data API's dev instances.json.
Run: uvicorn mock_apifabric:app --port 5055
"""
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()


class SignIn(BaseModel):
    UserId: str
    Password: str | None = None
    Mode: int = 3


@app.post("/access_token")
def access_token(body: SignIn):
    if body.UserId not in ("admin@demo.test", "essential@demo.test") or body.Password != "demo123":
        return {"Success": False, "Message": "Invalid user id or password", "Data": None}
    if body.Mode != 1:
        return {"Success": False, "Message": "No admin profile for this mode", "Data": None}
    if body.UserId == "essential@demo.test":
        instances = [{"Id": "DEMO-INSTANCE-3", "Name": "Essential Only Co"}]
    else:
        instances = [{"Id": "DEMO-INSTANCE-1", "Name": "zOrder Testing", "ConnString": "should-be-ignored"},
                     {"Id": "DEMO-INSTANCE-2", "Name": "Second Demo Co"},
                     {"Id": "DEMO-INSTANCE-3", "Name": "Essential Only Co"}]
    return {"Success": True, "Message": "Record retirve successfully", "Data": {
        "Token": "demo-token", "TokenValidity": "2099-01-01T00:00:00", "Instances": instances}}


# ---- stand-in for the ERP "connection details" API (Token + Instance -> DB details). Dev only.
from fastapi import Header, HTTPException  # noqa: E402

CALLS = {"connection": 0}


@app.get("/internal/connection")
def connection(z_auth_token: str = Header(""), instance_id: str = Header("", alias="Instance_Id", convert_underscores=False),
               x_internal_key: str = Header("")):
    CALLS["connection"] += 1
    if x_internal_key != "dev-service-key":
        raise HTTPException(401, "bad service key")
    if z_auth_token != "demo-token" or instance_id != "DEMO-INSTANCE-1":
        return {"Success": False, "Message": "Invalid token or company", "Data": None}
    return {"Success": True, "Data": {"ServerName": "demo-sql", "Port": "1433", "DatabaseName": "DemoDb",
                                      "UserName": "erp_readonly", "Password": "p;ss{w}ord",
                                      "Name": "zOrder Testing", "TokenValidity": "2099-01-01T00:00:00+05:30"}}


@app.get("/internal/calls")
def calls():
    return CALLS


# ---- stand-in for licenseInfo (instance -> UniReports edition), same shape as the real API. Dev only.
from pydantic import BaseModel as _BM  # noqa: E402

PLANS = {"DEMO-INSTANCE-1": "Standard", "DEMO-INSTANCE-2": "Standard", "DEMO-INSTANCE-3": "Essential"}
VALID_UPTO = {}  # instance -> "YYYY-MM-DDT00:00:00"; default far in the future


class LicenseQuery(_BM):
    baseProductId: str = ""


@app.post("/licenseInfo")
def license_info(q: LicenseQuery, z_auth_token: str = Header(""),
                 instance_id: str = Header("", alias="Instance_Id", convert_underscores=False)):
    if z_auth_token != "demo-token":
        return {"Data": None, "Success": False, "StatusCode": 401, "ErrorCode": 1, "Message": "Invalid token"}
    edition = PLANS.get(instance_id)
    rows = [] if not edition or q.baseProductId != "U01" else [{
        "ProductId": "U0102" if edition == "Standard" else "U0101", "ProductCategory": "UniReports",
        "ProductDescription": f"UniReports {edition} (1 Year Subscription)", "ProductName": f"UniReports {edition}",
        "BaseProductId": "U01", "BaseProductName": "UniReports", "IsOnTrial": True,
        "ValidUpto": VALID_UPTO.get(instance_id, "2099-03-31T00:00:00"), "IsValidLicense": True}]
    return {"Data": rows, "Success": True, "StatusCode": 0, "ErrorCode": 0, "Message": "Success"}


@app.post("/licenseInfo/_set")
def set_plan(instance: str, edition: str = "", valid_upto: str = ""):
    if edition:
        PLANS[instance] = edition
    if valid_upto:
        VALID_UPTO[instance] = valid_upto
    return {"ok": True}

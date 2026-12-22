from dataclasses import dataclass


@dataclass(frozen=True)
class Environment:
    name: str
    base_url: str
    # Samopodpisane certyfikaty są akceptowane tylko na TEST.
    allows_self_signed: bool


ENVIRONMENTS = {
    "test": Environment("test", "https://api-test.ksef.mf.gov.pl/v2", True),
    "demo": Environment("demo", "https://api-demo.ksef.mf.gov.pl/v2", False),
    "prod": Environment("prod", "https://api.ksef.mf.gov.pl/v2", False),
}

"""One place for every version the app reports (review F-20).

* APP_VERSION              - this application (UI + API + converter)
* PROJECT_STATE_VERSION    - layout of runtime/project_state.json
* GEOMETRY_PAYLOAD_VERSION - browser/semantic mesh payload from IFC
* SEMANTIC_SCHEMA_VERSION  - pedestrian-model JSON handed to the Geometry Engine
* ENGINE_CONTRACT          - the Geometry Engine the JSON is written for
* SUPPORTED_VISSIM         - Scoped Viswalk qualification summary
"""
APP_VERSION = "0.6.0"
PROJECT_STATE_VERSION = "0.7"
GEOMETRY_PAYLOAD_VERSION = "0.6"
SEMANTIC_SCHEMA_VERSION = "0.6.1"
# Bump when converter output changes, even if the JSON schema stays compatible.
SEMANTIC_CONVERTER_VERSION = "a6.4.1"
ENGINE_CONTRACT = "Geometry Engine v0.3 (engine/05_geometry_engine_v03.py)"
SUPPORTED_VISSIM = ("A6 reference: 2025 SP15 draft export on 4 models, initialization on 3, "
                    "2 ambulatory routes on test copies. 2026 SP10 crashed at COM startup. "
                    "Registration does not identify the installed SP.")

PRODUCT_NAME = "IFC Relay"
PRODUCT_TAGLINE = "IFC → INPX Model Builder"
COMPATIBILITY_NOTE = ("Prepares IFC models as INPX files for PTV Viswalk (tested with 2025 SP15, 2026 SP10 startup failed). "
                      "Independent tool; not made, endorsed or supported by PTV Group.")
CREDIT = "Orchestrated by KITTIPAT TANGITTINUNT"


def versions() -> dict[str, str]:
    return {
        "app_version": APP_VERSION,
        "project_state_version": PROJECT_STATE_VERSION,
        "geometry_payload_version": GEOMETRY_PAYLOAD_VERSION,
        "semantic_schema_version": SEMANTIC_SCHEMA_VERSION,
        "engine_contract": ENGINE_CONTRACT,
        "supported_vissim": SUPPORTED_VISSIM,
        "product_name": PRODUCT_NAME,
        "product_tagline": PRODUCT_TAGLINE,
        "compatibility_note": COMPATIBILITY_NOTE,
        "credit": CREDIT,
    }

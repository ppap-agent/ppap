"""Implementation and clause methods this leaf runs."""

RESOURCE = {
    "customer": "UAES",
    "preset_key": "U06",
    "carriers": {
        ".pdf": "audit.checker_lib.uaes.capability:UaesCapability",
        ".xls": "audit.checker_lib.uaes.capability:UaesCapability",
        ".xlsm": "audit.checker_lib.uaes.capability:UaesCapability",
        ".xlsx": "audit.checker_lib.uaes.capability:UaesCapability",
    },
    "methods": {"PCE:1": "rule_1", "PCE:2": "rule_2", "PCE:3": "rule_3", "PCE:4": "rule_4", "PCE:5": "rule_5", "PCE:6": "rule_6"},
}

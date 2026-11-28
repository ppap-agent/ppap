RESOURCE = {
    "customer": "UAES",
    "preset_key": "U16",
    "carriers": {
        ".pdf": "audit.checker_lib.uaes.process_flow:UaesProcessFlow",
        ".xls": "audit.checker_lib.uaes.process_flow:UaesProcessFlow",
        ".xlsm": "audit.checker_lib.uaes.process_flow:UaesProcessFlow",
        ".xlsx": "audit.checker_lib.uaes.process_flow:UaesProcessFlow",
    },
    "methods": {"PFD:1": "rule_1", "PFD:2": "rule_2", "PFD:3": "rule_3", "PFD:4": "rule_4"},
}

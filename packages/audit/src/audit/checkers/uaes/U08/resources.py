"""Implementation and clause methods this leaf runs."""

RESOURCE = {
    "customer": "UAES",
    "preset_key": "U08",
    "carriers": {
        ".docx": "audit.checker_lib.uaes.control_plan:UaesControlPlan",
        ".pdf": "audit.checker_lib.uaes.control_plan:UaesControlPlan",
        ".xls": "audit.checker_lib.uaes.control_plan:UaesControlPlan",
        ".xlsm": "audit.checker_lib.uaes.control_plan:UaesControlPlan",
        ".xlsx": "audit.checker_lib.uaes.control_plan:UaesControlPlan",
    },
    "methods": {
        "CP:1": "rule_1",
        "CP:2": "rule_2",
        "CP:3": "rule_3",
        "CP:4": "rule_4",
        "CP:5": "rule_5",
        "CP:6": "rule_6",
        "CP:7": "rule_7",
        "CP:8": "rule_8",
        "CP:9": "rule_9",
        "CP:10": "rule_10",
        "CP:11": "rule_11",
        "CP:12": "rule_12",
        "CP:13": "rule_13",
    },
}

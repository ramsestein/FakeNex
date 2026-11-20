"""Tables and columns FakeNex's clinical simulator produces (the DataNex model), frozen in code.

The simulator writes rows with exactly these names. ``compose`` uses this map to decide, for a context document that may
describe another database, which tables and columns the simulator can fill (same name, or renamed with ``sim(...)``) and
which ones are generated from the document's rules. It is a copy of the 30 tabular tables of ``context_2026-09-09.txt``
as of release 1.0.0; tests/test_compose.py checks that the shipped context document still matches it.
"""

SIM_COLUMNS = {
    'adm_disch': ('patient_ref', 'episode_ref', 'mot_ref', 'mot_descr', 'mot_type', 'load_date'),
    'administrations': ('patient_ref', 'episode_ref', 'treatment_ref', 'administration_date', 'route_ref', 'route_descr', 'prn', 'given', 'not_given_reason_ref', 'drug_ref', 'drug_descr', 'atc_ref', 'atc_descr', 'enum', 'quantity', 'quantity_planing', 'quantity_unit', 'load_date', 'care_level_ref'),
    'antibiograms': ('patient_ref', 'episode_ref', 'extrac_date', 'result_date', 'sample_ref', 'sample_descr', 'antibiogram_ref', 'micro_ref', 'micro_descr', 'antibiotic_ref', 'antibiotic_descr', 'result', 'sensitivity', 'load_date', 'care_level_ref'),
    'care_levels': ('patient_ref', 'episode_ref', 'care_level_ref', 'start_date', 'end_date', 'load_date', 'care_level_type_ref'),
    'demographics': ('patient_ref', 'birth_date', 'sex', 'natio_ref', 'natio_descr', 'health_area', 'postcode', 'load_date'),
    'diagnostic_related_groups': ('patient_ref', 'episode_ref', 'weight', 'drg_ref', 'severity_ref', 'severity_descr', 'mortality_risk_ref', 'mortality_risk_descr', 'mdc_ref', 'load_date'),
    'diagnostics': ('patient_ref', 'episode_ref', 'diag_date', 'diag_ref', 'catalog', 'code', 'diag_descr', 'class', 'poa', 'load_date'),
    'dic_lab_loinc': ('lab_sap_ref', 'lab_descr', 'units', 'loinc_code'),
    'dynamic_forms': ('patient_ref', 'episode_ref', 'ou_loc_ref', 'ou_med_ref', 'status', 'class_ref', 'class_descr', 'form_ref', 'form_descr', 'form_date', 'tab_ref', 'tab_descr', 'section_ref', 'section_descr', 'question_ref', 'question_descr', 'value_num', 'value_text', 'value_date', 'value_descr', 'load_date'),
    'encounters': ('patient_ref', 'episode_ref', 'date', 'load_date', 'ou_med_ref', 'ou_loc_ref', 'encounter_type', 'agen_ref', 'act_type_ref'),
    'episodes': ('patient_ref', 'episode_ref', 'episode_type_ref', 'start_date', 'end_date', 'load_date'),
    'exitus': ('patient_ref', 'exitus_date', 'load_date'),
    'health_issues': ('patient_ref', 'episode_ref', 'snomed_ref', 'snomed_descr', 'ou_med_ref', 'start_date', 'end_date', 'end_motive', 'load_date'),
    'lab_microbiologia': ('patient_ref', 'episode_ref', 'extrac_date', 'res_date', 'ou_med_ref', 'mue_ref', 'mue_descr', 'method_descr', 'micro_ref', 'micro_descr', 'result'),
    'labs': ('patient_ref', 'episode_ref', 'extrac_date', 'result_date', 'load_date', 'ou_med_ref', 'care_level_ref', 'lab_sap_ref', 'lab_descr', 'result_num', 'result_txt', 'units', 'lab_group_ref'),
    'micro': ('patient_ref', 'episode_ref', 'extrac_date', 'res_date', 'ou_med_ref', 'mue_ref', 'mue_descr', 'method_descr', 'positive', 'antibiogram_ref', 'micro_ref', 'micro_descr', 'num_micro', 'result_text', 'load_date', 'care_level_ref'),
    'movements': ('patient_ref', 'episode_ref', 'start_date', 'end_date', 'place_ref', 'ou_med_ref', 'ou_med_descr', 'ou_loc_ref', 'ou_loc_descr', 'care_level_type_ref', 'facility', 'load_date', 'care_level_ref'),
    'pathology_diagnostic': ('patient_ref', 'episode_ref', 'case_ref', 'case_date', 'sample_ref', 'diag_type', 'diag_code', 'diag_date', 'diag_descr', 'validated_by'),
    'pathology_sample': ('patient_ref', 'episode_ref', 'case_ref', 'case_date', 'sample_ref', 'sample_descr', 'validated_by'),
    'perfusions': ('patient_ref', 'episode_ref', 'treatment_ref', 'infusion_rate', 'rate_change_counter', 'start_date', 'end_date', 'load_date', 'care_level_ref'),
    'prescriptions': ('patient_ref', 'episode_ref', 'treatment_ref', 'prn', 'freq_ref', 'phform_ref', 'phform_descr', 'prescr_env_ref', 'adm_route_ref', 'route_descr', 'atc_ref', 'atc_descr', 'ou_loc_ref', 'ou_med_ref', 'start_drug_date', 'end_drug_date', 'load_date', 'drug_ref', 'drug_descr', 'enum', 'dose', 'unit', 'care_level_ref'),
    'procedures': ('patient_ref', 'episode_ref', 'ou_loc_ref', 'ou_med_ref', 'catalog', 'code', 'descr', 'text', 'place_ref', 'place_descr', 'class', 'start_date', 'load_date'),
    'provisions': ('patient_ref', 'episode_ref', 'ou_med_ref_order', 'prov_ref', 'prov_descr', 'level_1_ref', 'level_1_descr', 'level_2_ref', 'level_2_descr', 'level_3_ref', 'level_3_descr', 'category', 'start_date', 'end_date', 'accession_number', 'ou_med_ref_exec', 'start_date_plan', 'end_date_plan'),
    'rc': ('patient_ref', 'episode_ref', 'result_date', 'meas_type_ref', 'ou_loc_ref', 'ou_med_ref', 'rc_sap_ref', 'rc_descr', 'result_num', 'result_txt', 'units', 'care_level_ref', 'load_date'),
    'special_records': ('patient_ref', 'episode_ref', 'ou_loc_ref', 'ou_med_ref', 'status', 'class_ref', 'class_descr', 'form_ref', 'form_descr', 'tab_ref', 'tab_descr', 'section_ref', 'section_descr', 'question_ref', 'question_descr', 'start_date', 'end_date', 'value_num', 'value_text', 'value_descr', 'load_date'),
    'surgery': ('patient_ref', 'episode_ref', 'mov_ref', 'ou_med_ref', 'ou_loc_ref', 'operating_room', 'start_date', 'end_date', 'surgery_ref', 'surgery_code', 'surgery_code_descr'),
    'surgery_team': ('patient_ref', 'episode_ref', 'surgery_ref', 'task_ref', 'task_descr', 'employee'),
    'surgery_timestamps': ('patient_ref', 'episode_ref', 'event_label', 'event_descr', 'event_timestamp', 'surgery_ref'),
    'surgery_waiting_list': ('patient_ref', 'episode_ref', 'surgeon_code', 'waiting_list', 'planned_date', 'proc_ref', 'registration_date', 'requesting_physician', 'priority'),
    'tags': ('patient_ref', 'episode_ref', 'tag_ref', 'tag_group', 'tag_subgroup', 'tag_descr', 'inactive_atr', 'start_date', 'end_date', 'load_date'),
}

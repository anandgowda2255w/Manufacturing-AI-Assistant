from llm.date_resolver import requests_custom_range, resolve_dates


DATASET = ("2023-01-12", "2026-06-25")


def test_complete_dataset_synonyms_use_database_boundaries():
    phrases = ("complete dataset", "complete data", "complete data set", "entire dataset",
               "whole dataset", "full dataset", "entire data", "whole data set",
               "entire database", "whole database", "complete history", "entire history",
               "all records", "all available records")
    for phrase in phrases:
        resolved = resolve_dates(f"OEE for {phrase}", *DATASET)
        assert resolved == {"start_date": DATASET[0], "end_date": DATASET[1]}, phrase


def test_generic_data_phrases_about_a_subject_are_not_a_period():
    # 23 Nov 2026: "entire data of machines ... in the alarm state" ran over 2023-2026 instead of asking the period
    import re
    from llm.date_resolver import ALL_DATA_PATTERN, resolve_date_range
    about_a_subject = ("give me the entire data of machines in the database which were in the alarm state",
                       "entire data set of machines in alarm", "complete data for HMC-2", "all records of TC-28",
                       "whole data about downtime", "all data on VC-9", "full data from the plant",
                       "whole data set for the machines")
    for q in about_a_subject:
        assert resolve_dates(q, *DATASET) is None, q
        assert resolve_date_range(q, *DATASET, reference_date="2026-06-25").resolution_type != "complete_dataset", q
    assert not re.search(ALL_DATA_PATTERN, "all data of hmc-2")
    # the same words still mean the whole history when they name time, or stand alone
    for q in ("entire data", "alarms for the entire data set", "all data", "all records", "complete data",
              "entire data of the database", "complete data for all time", "all data from the history",
              "full data of the dataset"):
        assert resolve_dates(q, *DATASET) == {"start_date": DATASET[0], "end_date": DATASET[1]}, q
    assert re.search(ALL_DATA_PATTERN, "show all data")


def test_custom_range_detected_without_confusing_it_for_complete_dataset():
    assert requests_custom_range("use a custom date range")
    assert requests_custom_range("please select dates")
    assert not requests_custom_range("use the complete dataset")


def test_custom_range_dates_and_reversed_month_ranges_remain_resolvable():
    assert resolve_dates("from 2024-01-01 to 2024-02-01", *DATASET) == {
        "start_date": "2024-01-01", "end_date": "2024-02-01"}
    reversed_range = resolve_dates("from May to April", *DATASET)
    assert reversed_range["start_date"] > reversed_range["end_date"]

"""Write scripts/e2e/question_bank.json from the MFGAI-FactoryDB complete test question bank.

Questions whose dates lie after the last recorded history (2026-06-25) are skipped by request; X02 (a future
date) and X07 (an inverted range) are kept because they test error handling, not data.
"""
import json
import re
from pathlib import Path

SINGLE = """
P01 What is the total production of HMC-2?
P02 How many parts has VC-38 produced overall?
P03 Show the total production of VTL-4 for the complete available dataset.
P04 Show daily production for HMC-2.
P05 Compare the total production of HMC-2 and VC-38.
P06 Compare production across HMC-2, VC-38, and VTL-4.
P07 Which of these three machines has produced the most parts?
P08 Show production trends for VTL-4.
P09 Show production records for HMC-2 between 23 September 2026 and 28 October 2026.
P10 Which machine had the highest production on 25 October 2026?
P11 Show production by configured shift for VC-38.
P12 Which shift produced the most parts on HMC-2?
P13 Compare daily production across all three machines.
P14 Show the production breakdown for every configured shift on VTL-4.
P15 Give me a production summary for all three machines.
O01 What is the overall OEE of HMC-2?
O02 Calculate OEE for VC-38 for the complete available history.
O03 Show daily OEE for VTL-4.
O04 Compare OEE between HMC-2 and VC-38.
O05 Compare OEE across all three machines.
O06 Show availability, performance, and quality for HMC-2.
O07 Which OEE component is lowest for VC-38?
O08 Show shift-wise OEE for VTL-4.
O09 Which configured shift has the best OEE on HMC-2?
O10 Show the OEE trend for VC-38 over its available history.
O11 Compare the OEE of all three machines between 23 September and 28 October 2026.
O12 Why is the OEE of HMC-2 low? Use available production, downtime, and rejection evidence.
O13 Show the OEE components for all three machines.
O14 Which machine has the highest availability?
O15 Which machine has the highest quality?
D01 How much downtime did HMC-2 have?
D02 Show total downtime for VC-38 for the complete available history.
D03 Show daily downtime for VTL-4.
D04 Compare downtime between HMC-2 and VC-38.
D05 Compare downtime across all three machines.
D06 Show downtime by reason for HMC-2.
D07 What are the major downtime reasons for VC-38?
D08 Which machine experienced the highest downtime?
D09 Show shift-wise downtime for VTL-4.
D10 Which configured shift experienced the most downtime on HMC-2?
D11 Show downtime trends for all three machines.
D12 What percentage of available time was lost to downtime on VC-38?
D13 Show downtime events for HMC-2 in October 2026.
D14 Compare downtime reasons between HMC-2 and VTL-4.
S01 Show setup history for HMC-2.
S02 What is the total setup time of VC-38?
S03 Show all available setup events for VTL-4.
S04 How many setup events occurred on HMC-2?
S05 Show daily setup time for VC-38.
S06 Compare setup time between HMC-2 and VTL-4.
S07 Which of the three machines has the highest setup time?
S08 Show setup details for October 2026 on HMC-2.
S09 Show shift-wise setup time for VC-38.
S10 What was the longest setup event on VTL-4?
A01 Show alarm history for HMC-2.
A02 How many alarms occurred on VC-38?
A03 Show all available alarm records for VTL-4.
A04 What are the most frequent alarms on HMC-2?
A05 Show the latest 10 alarms on VC-38.
A06 Which of the three machines generated the most alarms?
A07 Compare alarm counts between HMC-2 and VTL-4.
A08 Show alarm history for HMC-2 during October 2026.
A09 Which alarm occurred most frequently on VC-38?
A10 Show alarm trends across all three machines.
R01 How many parts were rejected on HMC-2?
R02 What is the rejection rate of VC-38?
R03 Show the overall rejection rate for VTL-4.
R04 Show daily rejection quantities for HMC-2.
R05 What are the major rejection reasons for VC-38?
R06 Show rejection breakdown by reason for VTL-4.
R07 Which machine has the highest rejection rate?
R08 Compare rejection rates between HMC-2 and VC-38.
R09 Show shift-wise rejection quantities for HMC-2.
R10 What percentage of production was rejected across all three machines in October 2026?
E01 Show available production orders associated with HMC-2.
E02 Show the latest available production orders for VC-38.
E03 Show production order details associated with VTL-4.
E04 Show planned and actual production quantities for HMC-2 orders.
E05 Show production tasks executed on VC-38.
E06 Show rejected quantities for available VTL-4 production tasks.
E07 Which available production orders have the highest actual output?
E08 Compare planned and actual quantities for HMC-2 and VC-38.
E09 Show production task details for all three machines.
E10 Show orders imported between two dates.
SH01 Show all configured shifts for HMC-2.
SH02 How much did VC-38 produce in each configured shift?
SH03 Which shift has the highest production on VTL-4?
SH04 Compare production across all configured shifts on HMC-2.
SH05 Show OEE for every configured shift on VC-38.
SH06 Which shift has the lowest OEE on VTL-4?
SH07 Show downtime by shift for HMC-2.
SH08 Compare shift-wise rejection quantities across all three machines.
SH09 Show setup time by shift for VC-38.
SH10 Compare all configured shifts between 20 October and 28 October 2026.
C01 Compare HMC-2 and VC-38.
C02 Compare HMC-2 and VTL-4.
C03 Compare VC-38 and VTL-4.
C04 Compare production, OEE, and downtime for all three machines.
C05 Which machine performs better overall, based on available metrics?
C06 Compare OEE components across all three machines.
C07 Which machine has the lowest rejection rate?
C08 Which machine has the longest downtime?
C09 Compare setup time across all three machines.
C10 Give me a complete manufacturing performance comparison of HMC-2, VC-38, and VTL-4.
N01 How many parts did HMC-2 make?
N02 What's the total output of HMC-2?
N03 Give me the overall production quantity of HMC-2.
N04 How productive has VC-38 been?
N05 How efficiently is VTL-4 operating?
N06 Is HMC-2 losing too much time?
N07 What is causing production losses on VC-38?
N08 Give me a manufacturing performance summary for VTL-4.
N09 Which of these machines needs the most attention?
N10 Identify the major performance issues across HMC-2, VC-38, and VTL-4.
T01 Show total production for the complete available dataset on HMC-2.
T02 Show all available production records for VC-38.
T03 Calculate OEE since the beginning of available records for VTL-4.
T04 Show total downtime throughout the available history for HMC-2.
T05 Compare HMC-2 and VC-38 for all available records.
T06 Show rejection history for the complete available dataset on VTL-4.
T07 Show all available alarm records for HMC-2.
T08 Compare production between 1 October and 28 October 2026.
T09 Show production from September 2026 onward for all three machines.
T10 Compare HMC-2 and VTL-4 from 23 September to 28 October 2026.
T11 Show all available production since records began for VC-38.
T12 Give me overall manufacturing statistics for these three machines.
T13 Show the complete history, but only for October 2026.
T14 Show all available records before 1 October 2026.
T15 Compare the entire available history of HMC-2 with the entire available history of VC-38, and explain any coverage differences.
X01 Show production for a machine called UNKNOWN-MACHINE.
X02 Show OEE for HMC-2 on 1 January 2027.
X03 Compare HMC-2 with UNKNOWN-MACHINE.
X04 Show downtime for HMC-2 for a period with no records.
X05 Show production for 30 February 2026.
X06 Compare HMC-2 and VC-38 where one machine has missing records.
X07 Show production from 28 October 2026 to 23 September 2026.
X09 Show OEE for a period where production count is zero.
"""

CONVERSATIONS = {
    "CA": ["What is the total production of HMC-2?", "Show it by day.", "Now compare it with VC-38.",
           "Show only October 2026."],
    "CB": ["What is the OEE of HMC-2?", "Break it down into availability, performance, and quality.",
           "Which component is lowest?", "Compare that component with VTL-4."],
    "CC": ["Show production by shift for VC-38.", "Which shift produced the most?", "Show its OEE.",
           "Compare all shifts for HMC-2."],
    "CD": ["Show downtime for VTL-4.", "Break it down by reason.", "Which reason contributed the most?",
           "Compare that reason with HMC-2."],
    "CE": ["Show production of HMC-2.", "Show OEE of VC-38.", "Show downtime for VTL-4."],
}

# Dates after the last recorded history (2026-06-25) - skipped by request; X02/X07 test error handling.
_OUT_OF_RANGE = re.compile(r"\b2026\b.*\b(september|october|november)\b|\b(september|october|november)\b.*\b2026\b|"
                           r"\b(?:20|23|25|28)\s+(?:september|october)\b", re.I)
KEEP_ANYWAY = {"X02", "X07", "T14"}


def main():
    out, skipped = [], []
    for line in SINGLE.strip().splitlines():
        qid, question = line.split(" ", 1)
        if qid not in KEEP_ANYWAY and _OUT_OF_RANGE.search(question):
            skipped.append(qid)
            continue
        out.append({"id": qid, "question": question})
    for conv, turns in CONVERSATIONS.items():
        for n, question in enumerate(turns, 1):
            qid = f"{conv}{n}"
            if _OUT_OF_RANGE.search(question):
                skipped.append(qid)
                continue
            out.append({"id": qid, "question": question, "conversation": conv})
    path = Path(__file__).with_name("question_bank.json")
    path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"{len(out)} questions written; skipped (dates after 2026-06-25): {', '.join(skipped)}")


if __name__ == "__main__":
    main()

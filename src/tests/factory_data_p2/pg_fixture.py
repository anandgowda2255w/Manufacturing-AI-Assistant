"""SYNTHETIC PostgreSQL fixture for explicitly isolated integration tests.

All rows are authored by the tests, with expected values calculated by hand. This
is NOT FactoryDB data. The schema contains only the tables/columns that the P2 queries
read, taken from the FactoryDB source (the real DDL was not supplied). The daily
"views" are ordinary tables whose names follow FactoryDB's naming rule. When a test removes one,
the application runs FactoryDB's own view SELECT over machinerealtimehistory; TimescaleDB's
time_bucket is replaced by an equivalent function for the 15-minute buckets that SELECT uses.
The ERP tables live in ``public``, the only schema the order queries read.
"""
import os
import re
from datetime import datetime
from pathlib import Path

import pytest

import factory_data

DSN = os.environ.get("MFGAI_TEST_PG_DSN", "").strip()
EXPECTED_DATABASE = os.environ.get("MFGAI_TEST_PG_DATABASE", "").strip()
SCHEMA = "mfgai_it"


def connect():
    """Connect only to a caller-named isolated test database and verify its identity."""
    if not DSN:
        pytest.skip("MFGAI_TEST_PG_DSN is not configured; PostgreSQL integration fixture is disabled.")
    if not EXPECTED_DATABASE or "test" not in EXPECTED_DATABASE.lower():
        raise RuntimeError("MFGAI_TEST_PG_DATABASE must name the explicitly isolated test database.")
    import psycopg2
    conn = psycopg2.connect(DSN, connect_timeout=5)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            actual = cur.fetchone()[0]
        if actual.lower() == "factory" or actual != EXPECTED_DATABASE:
            raise RuntimeError("Refusing synthetic fixture setup: connected PostgreSQL database identity mismatch.")
        return conn
    except Exception:
        conn.close()
        raise


def accept_test_database():
    """Let the production connector open the verified test database instead of ``factory``. Returns the undo."""
    from factory_data import factory
    connect().close()                                            # skips or refuses unless it really is the test one
    original, factory.FACTORY_DATABASE = factory.FACTORY_DATABASE, EXPECTED_DATABASE.casefold()

    def undo():
        factory.FACTORY_DATABASE = original
    return undo


DDL = """
DROP SCHEMA IF EXISTS mfgai_it CASCADE; CREATE SCHEMA mfgai_it; SET search_path TO mfgai_it;
CREATE TABLE devicesettings(machineid text PRIMARY KEY, machinename text, groupid int, brandid int,
  historytype int, timecalculationtype int, ignorealarms boolean, pwrmax int, oprmax int, cutmax int, dtclasscalc int,
  categoryid int, inchargeid int, machinetype text, spinldethreshold int, feedthreshold int, enable1 boolean);
CREATE TABLE groupsettings(groupid int, groupname text);
CREATE TABLE categorysettings(categoryid int, categoryname text);
CREATE TABLE inchargesettings(inchargeid int, inchargename text);
CREATE TABLE machinebrandsettings(brandid int, brandname text);
CREATE TABLE mqttserversettings(frequencyinseconds int);
CREATE TABLE devicerawdatasettings(frequencyinseconds int);
CREATE TABLE othersettings(maxdiffpartcount int);
CREATE TABLE scriptsettings(oeeperfcalc int, defaultmsginseconds int);
CREATE TABLE downtimesettings(downtimecode text, downtimename text, downtimetype int, enable1 boolean);
CREATE TABLE alarmsettings(alarmcode text, brandid int, alarmdesc text, ignorealarm boolean);
CREATE TABLE machinerealtime(machineid text, status text, statusduration interval, alarmcode text,
  commondowntime text, commondowntimeduration interval, seldowntimetype int, alarmduration interval,
  spindlespeed text, actualfeedrate text, currentpartcount text, targetpartcount text, mainprogramname text,
  spindleoverride text, feedoverride text, productid text, operatorid text);
CREATE TABLE machinerealtimehistory(timestamp1 timestamp, machineid text, status text, orgstatus text, alarmcode text,
  {history_columns});
CREATE FUNCTION time_bucket(width interval, ts timestamp) RETURNS timestamp IMMUTABLE LANGUAGE sql
  AS $$ SELECT date_bin(width, ts, timestamp '2000-01-03') $$;
CREATE TABLE rejection(rejectionname text, description text);
CREATE TABLE rejectioncountdb(timestamp1 timestamp, shiftid int, machineid text, mainprogramname text,
  rejectedcount int, rejectionname text, userid text);
CREATE TABLE shiftsettings(slno int, shiftname text, starttime timestamp, endtime timestamp, totalhours numeric, enable1 boolean);
DROP TABLE IF EXISTS public.productionoutfile, public.productioninfile, public.workcentre;
CREATE TABLE public.workcentre(code text, machineid text, machinename text);
CREATE TABLE public.productioninfile(picode serial PRIMARY KEY, sapproductionorder text, sapproductionorderquatity text,
  sapfinishmaterialcode text,
  sapsetuptime text, sapcycletime text, sapmachineno text, sapworkcenterno text, saporderstatus text,
  assigned boolean, closed boolean);
CREATE TABLE public.productionoutfile(pocode serial PRIMARY KEY, picode int, sctworkcentercode text, sctstatus int,
  sctstartexecution timestamp, sctfinishexecution timestamp, sctpartoutputproductionqty numeric,
  sctrejectionqty numeric, sctrejectionreason text, sctoperatorid text, exported boolean);
CREATE TABLE machinerawdata(machineid text, timestamp1 timestamp, status text, alarmcode text, macro text,
  powerontime text, cuttingtime text, operationtime text, partcounttotal text);
"""

# Every history column FactoryDB's view SELECT reads, beyond the five the tests fill in
_NUMERIC = {"yieldcoefficient", "resetpartcount", "resetoperation", "resetpowertime", "resetcuttingtime",
            "clacpowertime", "clacoperationtime", "calccuttingtime", "calcstatusduration", "calcdowntimeduration",
            "calcalarmduration", "commondowntimeduration"}
_VIEW_SQL = (Path(factory_data.__file__).parent / "daily_view_query.sql").read_text(encoding="utf-8")
_COLUMNS = sorted(set(re.findall(r"machinerealtimehistory\.(\w+)", _VIEW_SQL))
                  - {"timestamp1", "machineid", "status", "orgstatus", "alarmcode"})


def _history_column(name):
    """FactoryDB writes 'NA' for a reading it does not have, never NULL."""
    if name in _NUMERIC:
        return f"{name} numeric DEFAULT {1 if name == 'yieldcoefficient' else 0}"
    return f"{name} text DEFAULT 'NA'"


DDL = DDL.replace("{history_columns}", ", ".join(_history_column(c) for c in _COLUMNS))

VIEW_DDL = """CREATE TABLE {name}(machineid text, starttime timestamp, endtime timestamp, status text,
  mainprogramname text, productid text, workorderid text, stdcycletime text, cntstatus bigint,
  yieldcoefficient numeric, powerontime text, cuttingtime text, operationtime text,
  powerontime_diff numeric, operationtime_diff numeric, cuttingtime_diff numeric, tpct numeric,
  resetpowertime numeric, resetcuttingtime numeric, resetpartcount numeric, resetoperation numeric,
  commondowntime text, commondttime numeric, alarmcode text)"""


def t(h, m=0, s=0, day=1):
    return datetime(2026, 10, day, h, m, s)


# (start, status, program, product, wo, sct, cnt, tpct, cutdiff, commondowntime, alarmcode)
DAY1_ROWS = [
    (t(6, 0), "11", "P1", "A", "W1", "30S", 100, 10, 400, "NA", "NA"),
    (t(6, 15), "11", "P1", "A", "W1", "30S", 100, 12, 380, "NA", "NA"),
    (t(6, 30), "12", "P1", "A", "W1", "30S", 60, 0, 0, "2", "NA"),
    (t(6, 45), "12", "P1", "A", "W1", "30S", 40, 0, 0, "2", "NA"),
    (t(7, 0), "12", "P1", "A", "W1", "30S", 30, 0, 0, "1", "NA"),
    (t(7, 15), "13", "P1", "A", "W1", "30S", 20, 0, 0, "NA", "101"),
    (t(7, 30), "13", "P1", "A", "W1", "30S", 10, 0, 0, "NA", "101"),
    (t(7, 45), "11", "P2", "B", "W2", "1M", 100, 5, 0, "NA", "NA"),
    (t(8, 0), "11", "P2", "B", "W2", "1M", 100, -3, 0, "NA", "NA"),      # counter decrease/reset
    (t(8, 15), "11", "P2", "B", "W2", "1M", 100, 5000, 0, "NA", "NA"),   # counter jump (>= 1000)
    (t(8, 30), "B", "P2", "B", "W2", "1M", 50, 0, 0, "NA", "NA"),
    (t(9, 0), "12", "P2", "B", "W2", "1M", 20, 0, 0, "2", "NA"),         # second setup episode
]
DAY2_ROWS = [(t(0, 15, day=2), "11", "P1", "A", "W1", "30S", 10, 3, 7, "NA", "NA")]


def load(conn):
    # Defense in depth: callers cannot pass an unchecked connection to DDL.
    with conn.cursor() as guard:
        guard.execute("SELECT current_database()")
        actual = guard.fetchone()[0]
    if not EXPECTED_DATABASE or "test" not in EXPECTED_DATABASE.lower() or actual != EXPECTED_DATABASE or actual.lower() == "factory":
        raise RuntimeError("Refusing synthetic fixture DDL outside the explicitly named test database.")
    cur = conn.cursor()
    cur.execute(DDL)
    cur.execute("INSERT INTO devicesettings(machineid,machinename,groupid,brandid,historytype,timecalculationtype,"
                "ignorealarms,pwrmax,oprmax,cutmax,dtclasscalc,categoryid,inchargeid,machinetype,spinldethreshold,"
                "feedthreshold,enable1) VALUES "
                "('M-001','Lathe 1',1,1,1,1,false,10,1000,1000,0,1,1,'CNC',10,10,true),"
                "('M-002','Raw machine',1,1,2,1,false,10,1000,1000,0,1,1,'CNC',10,10,true),"
                "('M-003','Type 3 machine',1,1,1,3,false,10,1000,1000,0,1,1,'CNC',10,10,true),"
                "('M-004','Disabled machine',1,1,1,1,false,10,1000,1000,0,1,1,'CNC',10,10,false),"
                "('M-005','No group record',99,1,1,1,false,10,1000,1000,0,1,1,'CNC',10,10,true)")
    cur.execute("INSERT INTO groupsettings VALUES (1,'ZONE 1')")
    cur.execute("INSERT INTO categorysettings VALUES (1,'LATHE')")
    cur.execute("INSERT INTO inchargesettings VALUES (1,'Supervisor')")
    cur.execute("INSERT INTO machinebrandsettings VALUES (1,'BRAND-X')")
    cur.execute("INSERT INTO mqttserversettings VALUES (5)")
    cur.execute("INSERT INTO devicerawdatasettings VALUES (1)")
    cur.execute("INSERT INTO othersettings VALUES (1000)")
    cur.execute("INSERT INTO scriptsettings VALUES (0, 60)")
    cur.execute("INSERT INTO downtimesettings VALUES ('1','Break',1,true),('2','Setup',1,true),"
                "('3','Load/unload',1,true),('4','Alarm',2,true),('999','Others',2,true),('9','Disabled',1,false)")
    cur.execute("INSERT INTO alarmsettings VALUES ('101',1,'Spindle overload',false),('102',1,'Door open',true)")
    cur.execute("INSERT INTO rejection VALUES ('Burr','Burr on edge'),('Crack','Crack in part')")
    cur.execute("INSERT INTO rejectioncountdb VALUES "
                "(%s,1,'M-001','P1',1,'Burr','u1'),(%s,1,'M-001','P2',2,'Crack','u2'),(%s,1,'M-001','P2',5,'Unlisted','u2')",
                (t(7, 0), t(8, 0), t(8, 5)))
    cur.execute("INSERT INTO shiftsettings VALUES (1,'A',%s,%s,8,true),(2,'B',%s,%s,8,true),(3,'C',%s,%s,8,true),(4,'Off',%s,%s,8,false)",
                (datetime(2000, 1, 1, 6), datetime(2000, 1, 1, 14), datetime(2000, 1, 1, 14), datetime(2000, 1, 1, 22),
                 datetime(2000, 1, 1, 22), datetime(2000, 1, 1, 6), datetime(2000, 1, 1, 1), datetime(2000, 1, 1, 2)))
    cur.execute("INSERT INTO public.workcentre VALUES ('WC1','M-001','Lathe 1')")
    cur.execute("INSERT INTO public.productioninfile(sapproductionorder,sapproductionorderquatity,sapfinishmaterialcode,sapsetuptime,assigned,closed) VALUES "
                "('100123','200','MAT-1','45',true,false),('100124','50','10','10',false,false)")
    cur.execute("INSERT INTO public.productionoutfile(picode,sctworkcentercode,sctstatus,sctstartexecution,sctpartoutputproductionqty,sctrejectionqty,exported) "
                "VALUES (1,'WC1',1,%s,50,2,true)", (t(6, 5),))
    for mid in ("m_001", "m_003"):
        for day, rows in ((1, DAY1_ROWS), (2, DAY2_ROWS)):
            name = f"{mid}_202610{day:02d}"
            cur.execute(VIEW_DDL.format(name=name))
            for r in rows:
                cur.execute(f"INSERT INTO {name} VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,'0','0','0',5,3,%s,%s,0,0,0,0,%s,%s,%s)",
                            (mid.upper().replace("_", "-"), r[0], r[0], r[1], r[2], r[3], r[4], r[5], r[6],
                             r[8], r[7], r[9], r[6] * 5, r[10]))
    # the history behind the day-2 view: a day with a view always has records
    cur.executemany("INSERT INTO machinerealtimehistory(timestamp1, machineid, status, orgstatus, alarmcode, "
                    "currentpartcounttotal) VALUES (%s,'M-001','11','11','NA',%s)",
                    [(t(0, 15, 0, day=2), "5"), (t(0, 15, 5, day=2), "8")])                      # 3 parts, as in the view
    # history for M-001 (current-state tests)
    cur.execute("INSERT INTO machinerealtimehistory VALUES (%s,'M-001','12','13','NA'),(%s,'M-001','11','11','NA')",
                (t(13, 0), t(13, 30)))
    # alarm-episode fixture rows (M-001): status / orgstatus / alarmcode, 5 s apart
    ep_rows = [(t(7, 15, 0), "13", "13", "101"), (t(7, 15, 5), "13", "13", "101"), (t(7, 15, 10), "12", "12", "NA"),
               (t(7, 15, 15), "13", "13", "101"), (t(7, 15, 20), "13", "13", "102"),
               (t(7, 15, 25), "12", "13", "103"), (t(7, 15, 30), "12", "13", "103"),     # rewritten by ignorealarms: orgstatus 13
               (t(7, 15, 35), "11", "11", "NA")]
    for ts, st, org, code in ep_rows:
        cur.execute("INSERT INTO machinerealtimehistory VALUES (%s,'M-001',%s,%s,%s)", (ts, st, org, code))
    cur.execute("INSERT INTO machinerealtimehistory VALUES (%s,'M-003','13',NULL,'101'),(%s,'M-003','13',NULL,'101'),"
                "(%s,'M-003','13','X','102')", (t(9, 0, 0), t(9, 0, 5), t(9, 30, 0)))        # unreliable orgstatus
    cur.execute("INSERT INTO machinerealtime VALUES "
                "('M-001','12',interval '771:57:44','-1','6',interval '771:57:44',3,interval '00:19:02',"
                "'0','0','12','200','O1234','100','100','NA','NA'),"
                "('M-004','11',interval '00:01:00','-1','NA',interval '00:00:00',0,interval '00:00:00',"
                "'900','100','1','2','O1','100','100','NA','NA')")
    # raw data for M-002 (history type 2)
    raw = [(t(6, 0, 0), "11", "NA", "NA", "1000000", "100000", "500000", "10"),
           (t(6, 0, 5), "11", "NA", "NA", "1005000", "103000", "504000", "12"),
           (t(6, 0, 10), "12", "2", "NA", "1010000", "103000", "504000", "12"),
           (t(6, 0, 15), "12", "2", "NA", "1015000", "103000", "504000", "12"),
           (t(6, 0, 20), "13", "NA", "101", "1020000", "103000", "504000", "12"),
           (t(6, 0, 25), "13", "NA", "101", "1025000", "103000", "504000", "12"),
           (t(6, 0, 30), "13", "NA", "102", "1030000", "103000", "504000", "12"),
           (t(6, 0, 35), "13", "NA", "101", "1035000", "103000", "504000", "12"),
           (t(6, 0, 40), "B", "NA", "NA", "B", "B", "B", "B")]
    for r in raw:
        cur.execute("INSERT INTO machinerawdata VALUES ('M-002',%s,%s,%s,%s,%s,%s,%s,%s)", (r[0], r[1], r[3], r[2], r[4], r[5], r[6], r[7]))
    conn.commit()

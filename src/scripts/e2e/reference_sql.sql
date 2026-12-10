-- Independent reference SQL for MFGAI validation (read-only).
-- Written from FactoryDB's documented rules on RAW tables, without MFGAI code or the daily-view SELECT:
--   * status time        = raw samples with that status x mqttserversettings.frequencyinseconds (5 s)
--                          (DBConnection.GetStatusTime raw overload)
--   * downtime by reason = status '12' samples grouped by commondowntime x frequency
--   * production         = sum of consecutive part-counter deltas within each view day, counting only
--                          0 <= delta < othersettings.maxdiffpartcount (forward-filled counter readings)
--   * rejection          = SUM(rejectioncountdb.rejectedcount) (GetRejetedCount)
--   * alarm records      = status '13' samples with alarmcode not in ('NA','-1') (GetAlarmCount, type 1)
-- Parameters (psql -v): mid, lo, hi  e.g. -v mid=_FACTORY00001D01M01 -v lo='2025-03-01 07:00:00' -v hi='2025-04-01 07:00:00'

-- R1: status seconds
SELECT status, count(*) * (SELECT frequencyinseconds FROM mqttserversettings LIMIT 1) AS seconds
FROM machinerealtimehistory
WHERE machineid = :'mid' AND timestamp1 BETWEEN :'lo' AND :'hi'
GROUP BY status ORDER BY status;

-- R2: downtime seconds by reason code (status 12)
SELECT commondowntime, count(*) * (SELECT frequencyinseconds FROM mqttserversettings LIMIT 1) AS seconds
FROM machinerealtimehistory
WHERE machineid = :'mid' AND timestamp1 BETWEEN :'lo' AND :'hi' AND status = '12'
GROUP BY commondowntime ORDER BY seconds DESC;

-- R3: production = counter deltas per calendar view day [d, d+1 day], FactoryDB tpct filter
WITH raw AS (
    SELECT date_trunc('day', timestamp1) AS vday, timestamp1,
           NULLIF(NULLIF(NULLIF(currentpartcounttotal, 'B'), 'NA'), '')::numeric AS c
    FROM machinerealtimehistory
    WHERE machineid = :'mid' AND timestamp1 BETWEEN :'lo' AND :'hi'
), filled AS (
    SELECT vday, timestamp1,
           max(c) OVER (PARTITION BY vday ORDER BY timestamp1 ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS c_f
    FROM raw
), deltas AS (
    SELECT lead(c_f) OVER (PARTITION BY vday ORDER BY timestamp1) - c_f AS d FROM filled
)
SELECT coalesce(sum(d) FILTER (WHERE d >= 0 AND d < (SELECT maxdiffpartcount FROM othersettings LIMIT 1)), 0) AS parts,
       count(*) FILTER (WHERE d < 0) AS negative_deltas,
       count(*) FILTER (WHERE d IS NULL) AS null_deltas
FROM deltas;

-- R4: rejected quantity
SELECT coalesce(sum(rejectedcount), 0) AS rejected
FROM rejectioncountdb WHERE machineid = :'mid' AND timestamp1 BETWEEN :'lo' AND :'hi';

-- R5: type-1 alarm records by code
SELECT alarmcode, count(*) AS records
FROM machinerealtimehistory
WHERE machineid = :'mid' AND timestamp1 BETWEEN :'lo' AND :'hi' AND status = '13' AND alarmcode NOT IN ('NA', '-1')
GROUP BY alarmcode ORDER BY records DESC;

-- R6: ERP planned vs actual per task (productioninfile = order input, productionoutfile = execution)
SELECT po.pocode, pi.sapproductionorder, pi.sapproductionorderquatity AS planned_qty,
       po.sctpartoutputproductionqty AS produced_qty, po.sctrejectionqty AS rejected_qty, po.sctstatus
FROM productionoutfile po
JOIN workcentre w ON w.code = po.sctworkcentercode
LEFT JOIN productioninfile pi ON pi.picode = po.picode
WHERE w.machineid = :'mid'
ORDER BY po.pocode;

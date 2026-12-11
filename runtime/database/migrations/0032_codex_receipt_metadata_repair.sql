-- Early development executions wrote the report path and start time in reverse order.
UPDATE codex_executions
SET report_path=started_at, started_at=report_path
WHERE report_path GLOB '????-??-??T*'
  AND instr(started_at, 'codex-artifacts') > 0;

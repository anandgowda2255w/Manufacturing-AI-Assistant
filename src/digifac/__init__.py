"""COSMOS / DigiFAC deterministic manufacturing logic (P2).

Every public calculation returns a :class:`digifac.results.Result` so callers
can tell apart a valid zero, no matching data, missing/invalid source data,
unavailable live input, stale data and an execution failure.

Source authority: the DigiFAC code base (``DigifacWebAPI``, ``DigifacAppLibrary``,
``DigifacApplicationUI``). Each module cites the DigiFAC function whose rule it
reproduces. Nothing here reads the database through the LLM; access goes
through :mod:`digifac.repository`.
"""

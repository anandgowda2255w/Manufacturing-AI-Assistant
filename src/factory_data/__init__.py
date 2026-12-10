"""MFGAI / FactoryDB deterministic manufacturing logic (P2).

Every public calculation returns a :class:`factory_data.results.Result` so callers
can tell apart a valid zero, no matching data, missing/invalid source data,
unavailable live input, stale data and an execution failure.

Source authority: the FactoryDB code base (``FactoryWebAPI``, ``FactoryAppLibrary``,
``FactoryApplicationUI``). Each module cites the FactoryDB function whose rule it
reproduces. Nothing here reads the database through the LLM; access goes
through :mod:`factory_data.repository`.
"""

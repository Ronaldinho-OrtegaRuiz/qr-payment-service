-- Snapshots de GET /stats: la pantalla lee el resultado ya calculado.
-- Los datos fuente (pagos, ventas, horario, facturas) no cambian.

CREATE TABLE IF NOT EXISTS public.stats_snapshot_revisions (
  drogueria_id bigint PRIMARY KEY REFERENCES public."droguerías"(id),
  revision bigint NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.stats_snapshots (
  drogueria_id bigint NOT NULL REFERENCES public."droguerías"(id),
  period text NOT NULL,
  year integer NOT NULL,
  month integer NOT NULL DEFAULT 0,
  as_of_date date NOT NULL,
  revision bigint NOT NULL,
  fresh boolean NOT NULL DEFAULT true,
  payload jsonb NOT NULL,
  computed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (drogueria_id, period, year, month),
  CONSTRAINT stats_snapshots_period_chk CHECK (period IN ('month', 'year')),
  CONSTRAINT stats_snapshots_month_chk CHECK (
    (period = 'month' AND month BETWEEN 1 AND 12)
    OR (period = 'year' AND month = 0)
  )
);

ALTER TABLE public.stats_snapshot_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.stats_snapshots ENABLE ROW LEVEL SECURITY;

COMMENT ON TABLE public.stats_snapshots IS
  'Resultado precalculado de GET /stats por droguería y periodo. Se invalida al cambiar pagos, ventas, horario o facturas.';

CREATE INDEX IF NOT EXISTS payments_drogueria_date_idx
  ON public.payments (drogueria_id, date);

-- Add extra_type to distinguish extra_t2 (accompanies T2) from extra_t3 (accompanies T3).
-- Default 't3' preserves existing rows as extra_t3 (the original extra).

ALTER TABLE public.schedule_extras
  ADD COLUMN IF NOT EXISTS extra_type text NOT NULL DEFAULT 't3';

-- Drop old unique constraint and create new one including extra_type
ALTER TABLE public.schedule_extras
  DROP CONSTRAINT IF EXISTS schedule_extras_unique_day;

ALTER TABLE public.schedule_extras
  ADD CONSTRAINT schedule_extras_unique_day_type UNIQUE (drogueria_id, work_date, extra_type);

-- Add check constraint to only allow 't2' or 't3'
ALTER TABLE public.schedule_extras
  ADD CONSTRAINT schedule_extras_type_check CHECK (extra_type IN ('t2', 't3'));

COMMENT ON COLUMN public.schedule_extras.extra_type IS
  'Which shift this extra accompanies: t2 or t3';

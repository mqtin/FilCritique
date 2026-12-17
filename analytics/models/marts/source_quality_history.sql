-- one row per source per day observed: source_quality as it was in that day's copy of the app's database.
-- Building the same copy again replaces its rows. The past can't be rebuilt, so --full-refresh is refused.
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['observed_on', 'source_name'],
    full_refresh=false
) }}

select
    cast(i.copied_at as date) as observed_on,
    q.source_name,
    q.critiques,
    q.linked,
    q.no_rule_matched,
    q.not_placed
from {{ ref('source_quality') }} q
cross join {{ source('app', 'copy_info') }} i

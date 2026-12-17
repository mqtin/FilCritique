-- one row per claim: [about, name, director, year, published]
with exploded as (
    select critique_url, source_name,
           unnest(cast(claims_json as json[])) as claim
    from {{ ref('stg_critiques') }}
    where not is_ignored
)
select
    critique_url,
    source_name,
    claim ->> 0                      as about,
    claim ->> 1                      as claimed_name,
    nullif(claim ->> 2, '')          as claimed_director,
    try_cast(claim ->> 3 as integer) as claimed_year
from exploded

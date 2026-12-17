select
    url                                   as critique_url,
    source                                as source_name,
    kind,
    title,
    try_cast(nullif(published, '') as date) as published_on,
    claims                                as claims_json,
    processed = 1                         as is_processed,
    ignored <> ''                         as is_ignored
from {{ source('app', 'critiques') }}

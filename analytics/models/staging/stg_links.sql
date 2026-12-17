select critique_url, 'film' as target_type, film_id as target_id, method
from {{ source('app', 'film_links') }}
union all
select critique_url, 'director', person_qid, method
from {{ source('app', 'person_links') }}

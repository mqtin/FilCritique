-- fails if a source is counted twice on the same day
select observed_on, source_name, count(*) as n
from {{ ref('source_quality_history') }}
group by 1, 2
having count(*) > 1

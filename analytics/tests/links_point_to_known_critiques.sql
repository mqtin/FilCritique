-- fails if it returns any row
select l.*
from {{ ref('stg_links') }} l
left join {{ ref('stg_critiques') }} c using (critique_url)
where c.critique_url is null

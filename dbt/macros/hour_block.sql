{% macro assign_hour_block(dep_hour_expr) %}
    case
        when {{ dep_hour_expr }} >= 5 and {{ dep_hour_expr }} < 8 then 'early'
        when {{ dep_hour_expr }} >= 8 and {{ dep_hour_expr }} < 11 then 'morning'
        when {{ dep_hour_expr }} >= 11 and {{ dep_hour_expr }} < 14 then 'midday'
        when {{ dep_hour_expr }} >= 14 and {{ dep_hour_expr }} < 17 then 'afternoon'
        when {{ dep_hour_expr }} >= 17 and {{ dep_hour_expr }} < 20 then 'evening'
        else 'late'
    end
{% endmacro %}

{% macro hour_block_multiplier(hour_block_expr) %}
    case lower(trim({{ hour_block_expr }}))
        when 'early' then 0.9514
        when 'morning' then 1.0207
        when 'midday' then 0.9910
        when 'afternoon' then 1.0108
        when 'evening' then 1.0306
        when 'late' then 0.9315
        else 1.00
    end
{% endmacro %}

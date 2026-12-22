-- Dépenses par mois (4 derniers mois)
SELECT substr(date,1,7) AS mois,
       SUM(montant::numeric) FILTER (WHERE montant::numeric < 0) AS sorties,
       SUM(montant::numeric) FILTER (WHERE montant::numeric > 0) AS entrees,
       SUM(montant::numeric) AS solde
FROM suivi_operations
WHERE date >= to_char(date_trunc('month', now()) - interval '3 months', 'YYYY-MM-DD')
GROUP BY 1 ORDER BY 1;
-- Où va l'argent : top 15 marchands sur 4 mois, avec moyenne mensuelle
SELECT COALESCE(NULLIF(contrepartie,''), libelle) AS marchand,
       COUNT(*) AS nb,
       SUM(montant::numeric) AS total,
       ROUND(SUM(montant::numeric) / 4, 2) AS moyenne_par_mois
FROM suivi_operations
WHERE montant::numeric < 0
  AND date >= to_char(date_trunc('month', now()) - interval '3 months', 'YYYY-MM-DD')
GROUP BY 1 ORDER BY total LIMIT 15;


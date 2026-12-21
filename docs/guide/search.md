# Search

Bayanat has a powerful search tool that allows searching every data field and creating advanced and complex queries. Available for Actors, Bulletins, and Incidents, and also for finding related items within any component.

## Quick Search

The main search box searches text fields (titles, descriptions, names) and the last update comment. Results update as you type.

## AI Search

AI search finds bulletins and actors by what they mean as well as by the words they contain. Turn on the **AI search** switch next to the bulletin or actor search box, then describe what you are looking for.

A search for "people queuing for bread" finds records about bread shortages and crowds at a bakery, including records written in Arabic that share no word with the query.

Each result carries a label that says why it is listed:

| Label | Meaning |
| --- | --- |
| Word match | The record contains the words you typed. |
| Similar meaning | The record was not matched on all of your words. It was found by meaning alone, so read it with that in mind. |
| In document text | The record was found through the text read from one of its attached documents (OCR), not through its title or description. Open the document to see the passage. |

### Writing a good query

- Describe what the record shows in a full sentence: who, what happened, where.
- Write in Arabic or English. Results come from records in both languages.
- One clear sentence works better than a few keywords or a long paragraph.
- For an exact name, number or ID, turn AI search off and use the normal search.

### How it works

- Results are ranked by meaning. The fields in Advanced Search, such as dates and labels, narrow the records that are ranked.
- A notice appears when you type an ID or a code, because AI search cannot look up an exact value. Another appears when no record matches all of your words, so you know the results are by meaning only.
- The map and the relations graph work with the normal search, so they are not available for actors found with AI search.
- You only see records your access roles allow, the same as everywhere else in Bayanat.
- The model runs on your organisation's own server. Record text and search queries stay there.
- For actors, AI search reads the name and the description of each actor profile. A search such as "teacher detained at a checkpoint" finds actors whose profiles describe that, in either language.
- AI search covers bulletins, actors and the text read from bulletin documents. Document text is searched only for users who are allowed to see media. Those users can tick **Document text only** to rank records by what their documents say and leave out matches on the title and description. It is available when your administrator has enabled it.

## Advanced Search

Access by clicking the button on the right side of the search bar. This opens a panel with every searchable field for the current entity type.

### Searchable Fields

| Entity | Fields |
| --- | --- |
| Bulletins | Title, description, sources, labels, locations, events, publish date, documentation date, status, assigned user, reviewer, access roles |
| Actors | Name, nickname, description, nationality, ethnography, sex, age, labels, sources, status, assigned user |
| Incidents | Title, description, locations, labels, potential violations, claimed violations, status |

### Operators

- **AND (default)**: Multiple values in the same field must all match
- **OR ("Any" checkbox)**: Any of the selected values will match
- **Exclude**: Negate a field to exclude matching results

### Date Searching

For date fields, you can specify:

- Exact date
- Date range (from/to)
- **Within**: A time window around the chosen date (e.g., within 7 days)

### Location Searching

Locations support hierarchical search. Selecting a parent location (e.g., a governorate) will also match items tagged with child locations (districts, subdistricts).

## Complex Search

"Refine/Extend Search" allows building multi-step queries by combining search queries with logical operators.

1. Run an initial search
2. Click "Refine/Extend Search"
3. Set new search parameters
4. Choose how to combine with previous results:
   - **AND**: Narrow results (must match both queries)
   - **OR**: Broaden results (match either query)
5. Repeat to build arbitrarily complex queries

This is useful for queries that can't be expressed in a single search, such as "Bulletins from Damascus OR Aleppo that mention detention AND are assigned to me."

## Long-Running Searches

Searches over large datasets can take longer than the server allows for an interactive request. Rather than failing, these continue in the background.

When this happens:

1. A message appears saying the search is continuing in the background
2. The search is re-run by a background worker without the interactive time limit
3. A notification arrives when the results are ready
4. Opening the notification returns you to the list with the results applied

Results stay available for 24 hours, after which the notification link expires. Very large result sets are capped, and the notification shows a `+` after the count when this happens.

Administrators can adjust the threshold, see [Configuration](/deployment/configuration).

## Saved Searches

Save current search parameters for quick reuse:

1. Run any search (simple or complex)
2. Click "Save Search"
3. Name the search
4. Access saved searches from the search bar dropdown

Saved searches store the full query, including complex multi-step queries.

# Labels

Labels are tags that can be added to Actors, Bulletins, and Incidents.

## Purpose

Labels allow for easy search and filtering. They can tag content, metadata, or be used for references and workflow control.

## Methodology

Labels are split into two lists:

- [Unverified Labels](/methodology/unverified-labels): Descriptive labels based on observations and source allegations
- [Verified Labels](/methodology/verified-labels): Neutral labels based on analyst observation and evidence

## Fields

::: tip Admin only
Labels administration dashboard is available to admins only.
:::

### Title

Bilingual name visible to users.

### Comment

Bilingual admin note (e.g., reason for creation).

### Parent

Creates a hierarchy of parent and child Labels. Useful for search.

### Type and Visibility Controls

- **Verified**: Checkbox to mark as verified (default is unverified)
- **Visibility**: Checkboxes to control visibility in Actors, Bulletins, and Incidents

## Import from CSV

Admins can bulk import labels from a CSV file saved as UTF-8. The first row is the header. Only `title` is required; the other columns are optional:

```csv
id,title,title_ar,comments,comments_ar,order,verified,for_bulletin,for_actor,for_incident,for_offline,parent_label_id
1,Violation Type,نوع الانتهاك,Top-level category,,1,true,true,false,true,false,
2,Arbitrary Detention,الاعتقال التعسفي,,,2,true,true,false,true,false,1
```

Blank cells are imported as empty, and blank yes/no columns as `false`. Either fill in `id` on every row or leave the column out to have ids assigned. To build a hierarchy, give each row an `id` above the labels already in the system and point `parent_label_id` at the parent's `id`. Titles must be unique among siblings. A file with an unknown column is rejected with a message that names it.

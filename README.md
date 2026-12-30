=========================================
 OMERO Tag Manager
=========================================

Description:
------------
This Python script connects to an OMERO server and provides a step-by-step
graphical interface (Tkinter) to manage ROI tags across multiple OMERO groups.

The application organizes tags into two categories using OMERO Tag Sets:

- Taxonomy: species and taxonomic names associated with ROIs.
- Features: ROI features and labels, such as good_photograph, contamination,
  ident_doubt, and other descriptive labels.

Users can import tags from one or multiple CSV files, add tags manually, view
existing tags, and search for species across different groups.

The script automatically checks whether tags already exist before creating them.
It also recognizes equivalent names by ignoring differences in capitalization,
underscores versus spaces, and trailing periods (e.g. "Laevigatosporites sp."
and "Laevigatosporites_sp" are treated as the same tag). This prevents duplicate
tags while preserving the original spelling of existing tags. New tags are saved
exactly as written in the CSV or text box.

Groups that still have the old "Classification" Tag Set get it renamed to
"Features" automatically the first time tags are loaded into that group. It is
the same Tag Set, so its tags and the ROIs using them are kept.

- Secure OMERO connection and group selection.
- Creates and manages Taxonomy and Features Tag Sets.
- Imports tags from CSV files or manual input.
- A single CSV can mix Taxonomy and Features tags (category column).
- Supports tag descriptions.
- Detects duplicates (in OMERO and inside the CSV) and reuses existing tags.
- Previews imports with the status of each tag and includes a Dry Run mode.
- Displays and searches tags across multiple groups.
- Reports tag usage in ROIs.
- Exports search results to CSV.
- Provides a live execution log and batch processing.

CSV File Format:
----------------
The CSV file supports the following columns:

- `tag` (required): Name of the tag to create or find.
  - Alternative column names: `name`, `species`, `especie`, `taxon`.
- `description` (optional): Description associated with new tags.
- `category` (optional): Tag Set where the tag goes: `taxonomy` or `features`.

Example (Taxonomy and Features in the same file):

tag,description,category
Laevigatosporites sp.,Monolete spore,taxonomy
Podocarpidites sp.,Bisaccate pollen,taxonomy
Spiniferites ramosus,Dinoflagellate cyst,taxonomy
good_photograph,High-quality image,features
contamination,Contamination detected,features
ident_doubt,Identification uncertain,features

If the `category` column is missing or empty in a row, the category assigned to the
CSV file in the interface is used for that row.

Any other value in `category` stops the preview with an error showing the file and
line number.

The OMERO groups where the tags are created are always the ones selected in the
application.

The script also supports CSV files with comma, semicolon, or tab delimiters.

A single-column CSV without a header is also supported, with one tag per line
(the category assigned to the file in the interface is used):

Laevigatosporites sp.
Podocarpidites sp.

Requirements:
-------------
The script requires the following Python libraries:

- omero-py
- tkinter (included in most Python distributions)
- csv, json, threading, queue, re (standard Python library)

Installation:
-------------
Before running the script, install the required package:

pip install omero-py

If `tkinter` is missing (common on some Linux distributions), install it manually:

sudo apt-get install python3-tk

Usage:
------
1. Run the script:
python Tags_manager.py

2. Login window: enter the OMERO server host, port, username, and password.
   Host, port and username are remembered; the password is never saved.

3. Groups window: select one or multiple OMERO groups from the list (Ctrl/Shift
   + click), use the "All" button to select all your groups at once, or enter
   Group IDs/names manually.

4. Select an operation from the main menu:
   - Load tags from CSV files.
   - Add tags manually.
   - View tags of the selected groups.
   - Search species across groups.
   - Change groups.

5. For CSV imports:
   - Select one or multiple CSV files.
   - Assign a default category to each file (used for rows without `category`).
   - Preview the tags and check their status in OMERO:
       NEW                       -> will be created
       ALREADY THERE - skip      -> already in the Tag Set, ignored
       exists - will link        -> tag exists outside the Tag Set, it is linked
       DUPLICATE in file - skip  -> repeated inside the CSV
       other tag set             -> warning: tag is in the other category
   - Choose Dry Run to test the operation or Run for Real to apply changes.
     After a Dry Run you can run for real directly from the log window.

6. The script checks whether each tag already exists in the selected group and
   Tag Set.

7. Existing tags are reused instead of duplicated. Tags that already belong to
   the correct Tag Set are automatically skipped and listed at the end.

8. New tags are created and linked to their corresponding Tag Sets.

9. For manual entry, select a category and enter the tag names (one per line or
   comma separated).

10. Use the search feature to look up species (one by one or from a CSV) across
    groups, see in which groups and Tag Sets each one is, how many ROIs use it,
    and export the results to CSV.

11. A live execution log displays the results, including created tags, linked
    tags, existing tags, skipped entries, and errors.

Author:
-------
This script was developed by **Daurys De Alba**.

Contact:
--------
- Email: daurysdealbaherra@gmail.com
- Email: DeAlbaD@si.edu

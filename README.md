=========================================
 OMERO ROI Tag Manager
=========================================

Description:
------------
This Python script connects to an OMERO server and provides a graphical interface to manage tags across multiple OMERO groups.

The application organizes tags into two categories using OMERO Tag Sets:

- Taxonomy: species and taxonomic names associated with ROIs.
- Classification: quality and status labels, such as good_photograph, contamination, and other classifications.

Users can import tags from one or multiple CSV files, add tags manually, view existing tags, and search for species across different groups.

The script automatically checks whether tags already exist before creating them. It also recognizes equivalent names by ignoring differences in capitalization, underscores versus spaces, and trailing periods. This prevents duplicate tags while preserving the original spelling of existing tags.

- Secure OMERO connection and group selection.
- Creates and manages Taxonomy and Classification Tag Sets.
- Imports tags from CSV files or manual input.
- Supports tag descriptions and group-specific assignments.
- Detects duplicates and reuses existing tags.
- Previews imports and includes a Dry Run mode.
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
- `category` (optional): Category of the tag (`taxonomy` or `classification`).
- `group` (optional): OMERO Group ID or name where the tag should be processed.

Example:

tag,description,category,group
Laevigatosporites sp.,Species identification,taxonomy,103
Podocarpidites sp.,Pollen identification,taxonomy,103
good_photograph,High-quality image,classification,104
contamination,Contamination detected,classification,104

The script also supports CSV files with comma, semicolon, or tab delimiters.

A single-column CSV without a header is also supported, with one tag per line:

Laevigatosporites sp
Podocarpidites sp.

If the `category` column is missing, the category assigned to the CSV file in the interface will be used.

If the `group` column is missing, the tags will be processed in the groups selected in the application.

Requirements:
-------------
The script requires the following Python libraries:

- omero-py
- tkinter (included in most Python distributions)
- csv (standard Python library)
- json (standard Python library)
- threading (standard Python library)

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

2. Enter the OMERO server host, port, username, and password.

3. Select one or multiple OMERO groups from the available groups list, or enter Group IDs/names manually.

4. Select an operation from the main menu:
   - Load tags from CSV files.
   - Add tags manually.
   - View tags of the selected groups.
   - Search species across groups.
   - Change groups.

5. For CSV imports:
   - Select one or multiple CSV files.
   - Assign a category to each file.
   - Preview the tags and check their status in OMERO.
   - Choose Dry Run to test the operation or Run for Real to apply changes.

6. The script checks whether each tag already exists in the selected group and Tag Set.

7. Existing tags are reused instead of duplicated. Tags that already belong to the correct Tag Set are automatically skipped.

8. New tags are created and linked to their corresponding Tag Sets.

9. For manual entry, select a category and enter the tag names.

10. Use the search feature to look up species across groups, check their Tag Set membership, and export the results to CSV.

11. A live execution log displays the results, including created tags, linked tags, existing tags, skipped entries, and errors.

Author:
-------
This script was developed by **Daurys De Alba**.

Contact:
--------
- Email: daurysdealbaherra@gmail.com
- Email: DeAlbaD@si.edu

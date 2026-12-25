#
#   This file is part of the taxopy package, available at:
#   https://github.com/apcamargo/taxopy
#
#   Taxopy is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation, either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program. If not, see <https://www.gnu.org/licenses/>.
#
#   Contact: antoniop.camargo@gmail.com

import http.client
import os
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
import zlib
from collections import OrderedDict

from taxopy.exceptions import DownloadError, ExtractionError, TaxidError

_DEFAULT_TAXDUMP_URL = "https://ftp.ncbi.nlm.nih.gov/pub/taxonomy/taxdump.tar.gz"
_DOWNLOAD_TIMEOUT = 60
_REQUIRED_TAXDB_FILES = ("nodes.dmp", "names.dmp")
_OPTIONAL_TAXDB_FILES = ("merged.dmp",)
_TAXDB_FILES = _REQUIRED_TAXDB_FILES + _OPTIONAL_TAXDB_FILES
_COPY_BUFFER_SIZE = 1024 * 1024


class TaxDb:
    """
    Create an object of the TaxDb class.

    Parameters
    ----------
    taxdb_dir : str, optional
        A directory to download NCBI's taxonomy database files to. If the
        directory does not exist it will be created.
    nodes_dmp : str, optional
        The path for a pre-downloaded `nodes.dmp` file. If both `nodes.dmp` and
        `names.dmp` are supplied NCBI's taxonomy database won't be downloaded.
    names_dmp : str, optional
        The path for a pre-downloaded `names.dmp` file. If both `names.dmp` and
        `nodes.dmp` are supplied NCBI's taxonomy database won't be downloaded.
    merged_dmp : str, optional
        The path for a pre-downloaded `merged.dmp` file.
    taxdump_url : str, optional
        The URL of the taxdump file (in .tar.gz) to be downloaded. By default,
        the latest version of NCBI's taxdump will be fetched.
    keep_files : bool, default False
        Keep downloaded `nodes.dmp`, `names.dmp`, and `merged.dmp` files after
        the TaxDb object is created. Ignored when `nodes_dmp` and `names_dmp`
        or `taxdb_dir` are supplied, or when existing files are reused.

    Attributes
    ----------
    taxid2name : dict
        A dictionary where the keys are taxonomic identifiers and the values are
        their corresponding scientific names.
    taxid2all_names : dict
        A two-level dictionary where the keys are the taxonomic identifiers,
        yielding a dictionary mapping the kinds of names from the NCBI
        taxonomy (e.g. "scientific name", "common name") to the corresponding
        names.
    taxid2parent: dict
        A dictionary where the keys are taxonomic identifiers and the values are
        the taxonomic identifiers of their corresponding parent taxon.
    taxid2rank: dict
        A dictionary where the keys are taxonomic identifiers and the values are
        their corresponding ranks.
    oldtaxid2newtaxid: dict or None
        A dictionary where the keys are legacy taxonomic identifiers and the
        values are their corresponding new identifiers. If pre-downloaded
        `nodes.dmp` and `names.dmp` files were provided but the `merged.dmp`
        file was not supplied, this attribute will be `None`.

    Raises
    ------
    DownloadError
        If the download of the taxonomy database fails.
    ExtractionError
        If the decompression of the taxonomy database fails.
    """

    def __init__(
        self,
        *,
        taxdb_dir: str | os.PathLike[str] | None = None,
        taxdump_url: str | None = None,
        nodes_dmp: str | os.PathLike[str] | None = None,
        names_dmp: str | os.PathLike[str] | None = None,
        merged_dmp: str | os.PathLike[str] | None = None,
        keep_files: bool = False,
    ):
        if bool(nodes_dmp) != bool(names_dmp):
            raise ValueError(
                "Both `nodes_dmp` and `names_dmp` must be provided together."
            )

        if nodes_dmp and names_dmp:
            self._taxdb_dir = os.fspath(taxdb_dir) if taxdb_dir else None
            self._nodes_dmp = os.fspath(nodes_dmp)
            self._names_dmp = os.fspath(names_dmp)
            self._merged_dmp = os.fspath(merged_dmp) if merged_dmp else None
            self._load_taxdb()
            return

        search_dir = os.fspath(taxdb_dir) if taxdb_dir else os.getcwd()
        nodes_dmp_path = os.path.join(search_dir, "nodes.dmp")
        names_dmp_path = os.path.join(search_dir, "names.dmp")
        merged_dmp_path = os.path.join(search_dir, "merged.dmp")

        if os.path.isfile(nodes_dmp_path) and os.path.isfile(names_dmp_path):
            self._taxdb_dir = search_dir
            self._nodes_dmp = nodes_dmp_path
            self._names_dmp = names_dmp_path
            self._merged_dmp = (
                merged_dmp_path if os.path.isfile(merged_dmp_path) else None
            )
            self._load_taxdb()
        elif taxdb_dir or keep_files:
            self._taxdb_dir = search_dir
            (
                self._nodes_dmp,
                self._names_dmp,
                self._merged_dmp,
            ) = self._download_taxonomy(search_dir, taxdump_url)
            self._load_taxdb()
        else:
            # Download and parse inside an isolated temp dir so cwd is untouched
            # and partial files are cleaned up on any exception
            self._taxdb_dir = None
            with tempfile.TemporaryDirectory() as tmp_dir:
                (
                    self._nodes_dmp,
                    self._names_dmp,
                    self._merged_dmp,
                ) = self._download_taxonomy(tmp_dir, taxdump_url)
                self._load_taxdb()

    def _load_taxdb(self):
        self._oldtaxid2newtaxid = (
            self._import_merged(self._merged_dmp) if self._merged_dmp else None
        )
        self._taxid2parent, self._taxid2rank = self._import_nodes()
        self._taxid2name, self._taxid2all_names = self._import_names()

    @property
    def taxid2name(self) -> dict[int, str]:
        return self._taxid2name

    @property
    def taxid2all_names(self) -> dict[int, dict[str, list[str]]]:
        return self._taxid2all_names

    @property
    def taxid2parent(self) -> dict[int, int]:
        return self._taxid2parent

    @property
    def taxid2rank(self) -> dict[int, str]:
        return self._taxid2rank

    @property
    def oldtaxid2newtaxid(self) -> dict[int, int] | None:
        return self._oldtaxid2newtaxid

    def _download_taxonomy(
        self, target_dir: str, url: str | None = None
    ) -> tuple[str, str, str | None]:
        download_url = url or _DEFAULT_TAXDUMP_URL
        os.makedirs(target_dir, exist_ok=True)
        # Stage inside target_dir so os.replace stays on the same filesystem
        # and failed downloads never leave partial .dmp files behind
        with tempfile.TemporaryDirectory(dir=target_dir) as staging_dir:
            archive_path = os.path.join(staging_dir, "taxdump.tar.gz")
            try:
                with (
                    urllib.request.urlopen(
                        download_url, timeout=_DOWNLOAD_TIMEOUT
                    ) as response,
                    open(archive_path, "wb") as fo,
                ):
                    shutil.copyfileobj(response, fo, length=_COPY_BUFFER_SIZE)
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                OSError,
                ValueError,
            ) as err:
                raise DownloadError(
                    f"Download of taxonomy files from {download_url} failed: {err}"
                ) from err

            extracted: dict[str, str] = {}
            try:
                with tarfile.open(archive_path, mode="r:*") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        filename = os.path.basename(member.name)
                        if filename not in _TAXDB_FILES:
                            continue
                        if filename in extracted:
                            raise ExtractionError(
                                f"Archive contains duplicate entries for {filename}."
                            )
                        member_file = tf.extractfile(member)
                        if member_file is None:
                            raise ExtractionError(
                                f"Could not extract {member.name} from archive."
                            )
                        dest_path = os.path.join(staging_dir, filename)
                        with member_file, open(dest_path, "wb") as fo:
                            shutil.copyfileobj(
                                member_file, fo, length=_COPY_BUFFER_SIZE
                            )
                        extracted[filename] = dest_path
            except ExtractionError:
                raise
            except (tarfile.TarError, OSError, EOFError, zlib.error) as err:
                raise ExtractionError(
                    f"Failed to extract taxonomy files from {download_url}: {err}"
                ) from err

            missing = [name for name in _REQUIRED_TAXDB_FILES if name not in extracted]
            if missing:
                raise ExtractionError(
                    f"Archive is missing required files: {', '.join(missing)}."
                )

            final_paths: dict[str, str] = {}
            for filename, staged_path in extracted.items():
                final_path = os.path.join(target_dir, filename)
                os.replace(staged_path, final_path)
                final_paths[filename] = final_path

            # Remove stale optional files (e.g. merged.dmp) so a later reuse
            # of target_dir does not use them with the newly extracted dump
            for filename in _OPTIONAL_TAXDB_FILES:
                if filename not in extracted:
                    stale_path = os.path.join(target_dir, filename)
                    if os.path.isfile(stale_path) or os.path.islink(stale_path):
                        os.remove(stale_path)

        return (
            final_paths["nodes.dmp"],
            final_paths["names.dmp"],
            final_paths.get("merged.dmp"),
        )

    def _import_merged(self, merged_dmp: str) -> dict[int, int]:
        oldtaxid2newtaxid: dict[int, int] = {}
        with open(merged_dmp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.split("\t")
                taxid = int(line[0])
                merged = int(line[2])
                oldtaxid2newtaxid[taxid] = merged
        return oldtaxid2newtaxid

    def _import_nodes(self) -> tuple[dict[int, int], dict[int, str]]:
        taxid2parent: dict[int, int] = {}
        taxid2rank: dict[int, str] = {}
        with open(self._nodes_dmp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.split("\t")
                taxid = int(line[0])
                parent = int(line[2])
                rank = line[4].strip()
                taxid2parent[taxid] = parent
                taxid2rank[taxid] = rank
        if self._oldtaxid2newtaxid:
            for oldtaxid, newtaxid in self._oldtaxid2newtaxid.items():
                taxid2rank[oldtaxid] = taxid2rank[newtaxid]
                taxid2parent[oldtaxid] = taxid2parent[newtaxid]
        return taxid2parent, taxid2rank

    def _import_names(self) -> tuple[dict[int, str], dict[int, dict[str, list[str]]]]:
        taxid2name: dict[int, str] = {}
        taxid2all_names: dict[int, dict[str, list[str]]] = {}

        with open(self._names_dmp, "r", encoding="utf-8") as f:
            for line in f:
                fields = line.strip("\n").split("\t")
                kind = fields[6]
                taxid = int(fields[0])
                name = fields[2].strip()

                if kind == "scientific name":
                    taxid2name[taxid] = name

                if taxid not in taxid2all_names:
                    taxid2all_names[taxid] = {}

                if kind not in taxid2all_names[taxid]:
                    taxid2all_names[taxid][kind] = []

                taxid2all_names[taxid][kind].append(name)

        if self._oldtaxid2newtaxid:
            for oldtaxid, newtaxid in self._oldtaxid2newtaxid.items():
                taxid2name[oldtaxid] = taxid2name[newtaxid]
                taxid2all_names[oldtaxid] = taxid2all_names[newtaxid]

        return taxid2name, taxid2all_names


class Taxon:
    """
    Create an object of the Taxon class.

    Parameters
    ----------
    taxid : int
        A NCBI taxonomic identifier.
    taxdb : TaxDb
        A TaxDb object.

    Attributes
    ----------
    taxid : int
        The NCBI taxonomic identifier the object represents (e.g., 9606).
    name: str
        The name of the taxon (e.g., 'Homo sapiens').
    all_names: dict
        All names of the taxon as a dictionary, mapping kind to the list of names
        (e.g., `all_names['authority'] = ['Homo sapiens Linnaeus, 1758']`,
        `all_names['genbank common name'] = ['human']`. In many cases, only one
        name is provided, but e.g. for `common name` multiple names may be available.
    rank: str
        The rank of the taxon (e.g., 'species').
    legacy_taxid: bool
        A boolean that represents whether the NCBI taxonomic identifier was
        merged to another identifier (`True`) or not (`False`). If pre-downloaded
        `nodes.dmp` and `names.dmp` files were provided to build `taxdb` but the
        `merged.dmp` file was not supplied, this attribute will be `None`.
    taxid_lineage: list
        An ordered list containing the taxonomic identifiers of the whole lineage
        of the taxon, from the most specific to the most general.
    name_lineage: list
        An ordered list containing the names of the whole lineage of the taxon,
        from the most specific to the most general.
    rank_lineage: list
        An ordered list containing the rank names of the whole lineage of the
        taxon, from the most specific to the most general.
    ranked_name_lineage : list
        An ordered list of tuples, where each tuple represents a rank in the
        lineage, with the first element denoting the rank name and the second
        indicating the taxon's name.
    ranked_taxid_lineage : list
        An ordered list of tuples, where each tuple represents a rank in the
        lineage, with the first element denoting the rank name and the second
        indicating the taxon's taxonomic identifier.
    rank_taxid_dictionary: dict
        A dictionary where the keys are named ranks and the values are the taxids
        of the taxa that correspond to each of the named ranks in the lineage.
    rank_name_dictionary: dict
        A dictionary where the keys are named ranks and the values are the names
        of the taxa that correspond to each of the named ranks in the lineage.

    Methods
    -------
    parent(taxdb)
        Returns a Taxon object of the parent node.

    Raises
    ------
    TaxidError
        If the input integer is not a valid NCBI taxonomic identifier.
    """

    _legacy_taxid: bool | None

    def __init__(self, taxid: int, taxdb: TaxDb):
        self._taxid = taxid
        if self.taxid not in taxdb.taxid2name:
            raise TaxidError(
                "The input integer is not a valid NCBI taxonomic identifier."
            )
        self._name = taxdb.taxid2name[self.taxid]
        self._all_names = taxdb.taxid2all_names[self.taxid]
        self._rank = taxdb.taxid2rank[self.taxid]
        if taxdb.oldtaxid2newtaxid is not None:
            self._legacy_taxid = self.taxid in taxdb.oldtaxid2newtaxid
        else:
            self._legacy_taxid = None
        self._taxid_lineage = self._find_lineage(taxdb.taxid2parent)
        self._name_lineage = self._convert_to_names(taxdb.taxid2name)
        self._rank_lineage = [taxdb._taxid2rank[taxid] for taxid in self.taxid_lineage]
        (
            self._rank_taxid_dictionary,
            self._rank_name_dictionary,
        ) = self._convert_to_rank_dictionary(taxdb.taxid2rank, taxdb.taxid2name)

    @property
    def taxid(self) -> int:
        return self._taxid

    @property
    def name(self) -> str:
        return self._name

    @property
    def all_names(self) -> dict[str, list[str]]:
        return self._all_names

    @property
    def rank(self) -> str:
        return self._rank

    @property
    def legacy_taxid(self) -> bool | None:
        return self._legacy_taxid

    @property
    def taxid_lineage(self) -> list[int]:
        return self._taxid_lineage

    @property
    def name_lineage(self) -> list[str]:
        return self._name_lineage

    @property
    def rank_lineage(self) -> list[str]:
        return self._rank_lineage

    @property
    def ranked_taxid_lineage(self) -> list[tuple[str, int]]:
        return list(zip(self.rank_lineage, self.taxid_lineage))

    @property
    def ranked_name_lineage(self) -> list[tuple[str, str]]:
        return list(zip(self.rank_lineage, self.name_lineage))

    @property
    def rank_taxid_dictionary(self) -> dict[str, int]:
        return self._rank_taxid_dictionary

    @property
    def rank_name_dictionary(self) -> dict[str, str]:
        return self._rank_name_dictionary

    def parent(self, taxdb) -> "Taxon":
        """
        Returns the parent node of the taxon.

        Returns
        -------
        Taxon
            The Taxon object of the parent node.
        """
        parent_taxid = taxdb.taxid2parent[self.taxid]
        return Taxon(parent_taxid, taxdb)

    def _find_lineage(self, taxid2parent):
        current_taxid = self.taxid
        lineage = [current_taxid]
        while taxid2parent[current_taxid] != current_taxid:
            current_taxid = taxid2parent[current_taxid]
            lineage.append(current_taxid)
        return lineage

    def _convert_to_names(self, taxid2name):
        return [taxid2name[taxid] for taxid in self.taxid_lineage]

    def _convert_to_rank_dictionary(self, taxid2rank, taxid2name):
        rank_taxid_dictionary = OrderedDict()
        rank_name_dictionary = OrderedDict()
        for taxid in self.taxid_lineage:
            rank = taxid2rank[taxid]
            if rank != "no rank":
                rank_taxid_dictionary[rank] = taxid
                rank_name_dictionary[rank] = taxid2name[taxid]
        return rank_taxid_dictionary, rank_name_dictionary

    def __str__(self) -> str:
        lineage = [
            f"{rank[0]}__{name}" for rank, name in self.rank_name_dictionary.items()
        ]
        return ";".join(reversed(lineage))

    def __repr__(self) -> str:
        return str(self)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Taxon):
            return NotImplemented
        return self.taxid_lineage == other.taxid_lineage

    def __hash__(self) -> int:
        return hash(self.taxid)


class _AggregatedTaxon(Taxon):
    """
    Create an object of the _AggregatedTaxon class.

    Parameters
    ----------
    taxid : int
        A NCBI taxonomic identifier.
    taxdb : TaxDb
        A TaxDb object.
    agreement : float
        Level of agreement of the aggregated taxonomy.
    aggregated_taxa : list
        List of the aggregated taxonomic identifiers.

    Attributes
    ----------
    taxid : int
        The NCBI taxonomic identifier the object represents (e.g., 9606).
    name: str
        The name of the taxon (e.g., 'Homo sapiens').
    rank: str
        The rank of the taxon (e.g., 'species').
    legacy_taxid: bool
        A boolean that represents whether the NCBI taxonomic identifier was
        merged to another identifier (`True`) or not (`False`).
    taxid_lineage: list
        An ordered list containing the taxonomic identifiers of the whole lineage
        of the taxon, from the most specific to the most general.
    name_lineage: list
        An ordered list containing the names of the whole lineage of the taxon,
        from the most specific to the most general.
    rank_lineage: list
        An ordered list containing the rank names of the whole lineage of the
        taxon, from the most specific to the most general.
    ranked_name_lineage : list
        An ordered list of tuples, where each tuple represents a rank in the
        lineage, with the first element denoting the rank name and the second
        indicating the taxon's name.
    ranked_taxid_lineage : list
        An ordered list of tuples, where each tuple represents a rank in the
        lineage, with the first element denoting the rank name and the second
        indicating the taxon's taxonomic identifier.
    rank_taxid_dictionary: dict
        A dictionary where the keys are named ranks and the values are the taxids
        of the taxa that correspond to each of the named ranks in the lineage.
    rank_name_dictionary: dict
        A dictionary where the keys are named ranks and the values are the names
        of the taxa that correspond to each of the named ranks in the lineage.
    agreement: float
        Level of agreement of the aggregated taxonomy.
    aggregated_taxa: list
        List of the aggregated taxonomic identifiers.

    Raises
    ------
    TaxidError
        If the input string is not a valid NCBI taxonomic identifier.
    """

    def __init__(
        self, taxid: int, taxdb: TaxDb, agreement: float, aggregated_taxa: list[int]
    ):
        super().__init__(taxid, taxdb)
        self._agreement = agreement
        self._aggregated_taxa = aggregated_taxa

    @property
    def agreement(self) -> float:
        return self._agreement

    @property
    def aggregated_taxa(self) -> list[int]:
        return self._aggregated_taxa

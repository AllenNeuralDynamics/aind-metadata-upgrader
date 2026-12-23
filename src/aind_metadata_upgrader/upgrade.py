"""Main entrypoint for upgrader"""

import traceback
import copy
import logging

from aind_data_schema.core.acquisition import Acquisition
from aind_data_schema.core.data_description import DataDescription
from aind_data_schema.core.instrument import Instrument
from aind_data_schema.core.metadata import Metadata
from aind_data_schema.core.procedures import Procedures
from aind_data_schema.core.processing import Processing
from aind_data_schema.core.quality_control import QualityControl
from aind_data_schema.core.subject import Subject
from packaging.version import Version
from pydantic import ValidationError

from aind_metadata_upgrader.upgrade_mapping import MAPPING
from aind_metadata_upgrader.utils.normalizers import pre_upgrade_normalize
from aind_metadata_upgrader.utils.v1v2_metadata_utils import repair_metadata

CORE_FILES = [
    "subject",
    "data_description",
    "procedures",
    "instrument",
    "processing",
    "acquisition",
    "quality_control",
    "model",
    "rig",
    "session",
]

UPGRADE_VERSIONS = {
    "data_description": DataDescription.model_fields["schema_version"].default,
    "instrument": Instrument.model_fields["schema_version"].default,
    "subject": Subject.model_fields["schema_version"].default,
    "quality_control": QualityControl.model_fields["schema_version"].default,
    "rig": Instrument.model_fields["schema_version"].default,
    "processing": Processing.model_fields["schema_version"].default,
    "procedures": Procedures.model_fields["schema_version"].default,
    "acquisition": Acquisition.model_fields["schema_version"].default,
    "session": Acquisition.model_fields["schema_version"].default,
    "metadata": Metadata.model_fields["schema_version"].default,
}

TYPE_MAPPING = {
    "data_description": DataDescription,
    "instrument": Instrument,
    "subject": Subject,
    "quality_control": QualityControl,
    "rig": Instrument,
    "processing": Processing,
    "procedures": Procedures,
    "acquisition": Acquisition,
    "session": Acquisition,
    "metadata": Metadata,
}

CORE_MAPPING = {
    "rig": "instrument",
    "session": "acquisition",
}


class Upgrade:
    """Main entrypoint to the metadata-upgrader"""

    def __init__(self, record: dict, skip_metadata_validation: bool = False):
        """Initialize the upgrader"""

        self.data = record
        # Only these sections are read as untouched context by core upgraders. Copying
        # them preserves that contract without recursively copying large procedure and
        # acquisition payloads for every record.
        self.raw_data = record.copy()
        for core_file in ("instrument", "rig", "data_description"):
            if core_file in record:
                self.raw_data[core_file] = copy.deepcopy(record[core_file])
        self.skip_metadata_validation = skip_metadata_validation

        # Apply pre-upgrade normalisations (e.g. align camera names between
        # session and rig before the individual upgraders run).
        self.data = pre_upgrade_normalize(self.data)

        core_files = self._process_core_files()

        core_files = self._repair_missing_procedures(core_files)

        self.upgrade_metadata(core_files)

    def _repair_missing_procedures(self, core_files: dict) -> dict:
        """If the Procedures are missing but subject is present, create an empty Procedures"""
        if "procedures" not in core_files or core_files["procedures"] is None:
            if "subject" in core_files and core_files["subject"] is not None:
                logging.warning("Procedures core file is missing but subject is present. Adding empty Procedures.")
                core_files["procedures"] = Procedures(subject_id=core_files["subject"]["subject_id"]).model_dump()

        return core_files

    def _determine_expected_core_files(self) -> list:
        """Determine what core files we have and what outputs we expect"""
        expected_core_files = []
        for core_file in CORE_FILES:
            if core_file in self.data and self.data[core_file]:
                # We have data for this file
                expected_core_files.append(CORE_MAPPING.get(core_file, core_file))
        return expected_core_files

    def _process_core_files(self) -> dict:
        """Process all available core files"""
        core_files = {}
        for core_file in CORE_FILES:
            if core_file in self.data and self.data[core_file]:
                target_key = CORE_MAPPING.get(core_file, core_file)

                # Only process if we haven't already processed the target key
                if target_key not in core_files:
                    core_files[target_key] = self.upgrade_core_file(core_file)
        return core_files

    def save(self):
        """Save the upgraded metadata to a standard file"""
        self.metadata.write_standard_file()

    def _try_validate(self, core_file: str, data: dict):
        """Try to validate the core file data against its schema"""
        if core_file not in TYPE_MAPPING:
            raise ValueError(f"Core file '{core_file}' is not recognized for validation")

        try:
            return TYPE_MAPPING[core_file].model_validate(data).model_dump()
        except ValidationError as e:
            if core_file == "processing" and data.get("dependency_graph") is not None:
                # Only discard the graph if the rest of processing validates unchanged.
                processing = Processing.model_validate({**data, "dependency_graph": None})
                logging.warning("Dropping invalid processing dependency_graph: %s", e)
                return processing.model_dump()
            if core_file == "procedures":
                logging.warning(f"procedures validation failed, using model_construct: {e}")
                return TYPE_MAPPING[core_file].model_construct(**data).model_dump()
            traceback.print_exc()
            raise ValueError(f"Failed to validate {core_file}: {e}")

    def _pre_validate_procedures(self, metadata: dict) -> tuple[dict, object]:
        """Pre-validate procedures to avoid validation errors during metadata validation.

        Returns (metadata_dict, invalid_procedures_or_None). If procedures couldn't be
        validated, invalid_procedures_or_None holds the model_construct result so it can
        be swapped back in after Metadata is built.
        """
        invalid_procedures = None
        if "procedures" in metadata and metadata["procedures"] is not None:
            try:
                metadata["procedures"] = Procedures.model_validate(metadata["procedures"]).model_dump()
            except ValidationError as e:
                logging.warning(f"Procedures validation failed, using model_construct: {e}")
                invalid_procedures = Procedures.model_construct(**metadata["procedures"])
                # Temporarily replace with an empty valid Procedures so Metadata(**metadata)
                # can run its validators (e.g. coordinate_system_validator) on the rest
                # of the metadata without crashing on the invalid procedures sub-tree.
                metadata["procedures"] = Procedures(
                    subject_id=metadata["procedures"].get("subject_id", "unknown")
                ).model_dump()
        return metadata, invalid_procedures

    def upgrade_metadata(self, new_core_files: dict):
        """Use the metadata upgrader to upgrade and validate the metadata"""

        original_metadata_version = Version(self.data.get("schema_version", "0.0.0"))

        upgraded_data = self.data.copy()
        for core_file in CORE_FILES:
            if core_file in upgraded_data:
                del upgraded_data[core_file]  # Remove core files from the original data
        upgraded_data.update(new_core_files)  # Add upgraded core files

        if self.skip_metadata_validation:
            self.metadata = Metadata.model_construct(**upgraded_data)
            return

        for specifier_set, upgrader in MAPPING["metadata"]:
            if original_metadata_version in specifier_set:
                upgraded_data = upgrader().upgrade(upgraded_data, UPGRADE_VERSIONS["metadata"])

        metadata = repair_metadata(upgraded_data)

        # Handle procedures specially - allow it to fail validation
        metadata, invalid_procedures = self._pre_validate_procedures(metadata)

        try:
            self.metadata = Metadata(**metadata)
        except Exception as e:
            raise ValueError(f"Failed to validate Metadata: {e}")

        # Swap the invalid procedures back in now that validation has passed
        if invalid_procedures is not None:
            self.metadata.procedures = invalid_procedures

    def upgrade_core_file(self, core_file: str):
        """Initialize one core file"""

        if core_file not in self.data:
            raise ValueError(f"Core file '{core_file}' not found in record")

        core_data = self.data[core_file].copy()  # Make a copy to avoid modifying the original data

        if not core_data:
            print(f"No data found for {core_file}, skipping upgrade")
            return None

        if "schema_version" in core_data:
            original_schema_version = Version(core_data["schema_version"])
        else:
            original_schema_version = Version("0.0.0")  # Default to 0.0.0 if not present
        upgraded_schema_version = Version(UPGRADE_VERSIONS[core_file])

        upgraded_data = core_data.copy()
        if original_schema_version != upgraded_schema_version:
            # Apply all upgraders (in order) that match the original schema version
            for specifier_set, upgrader in MAPPING[core_file]:
                if original_schema_version in specifier_set:
                    upgrader_instance = upgrader()
                    if core_file == "quality_control" and not self.skip_metadata_validation:
                        upgraded_data = upgrader_instance.upgrade(
                            core_data,
                            UPGRADE_VERSIONS[core_file],
                            metadata=self.raw_data,
                            return_model=True,
                        )
                    else:
                        upgraded_data = upgrader_instance.upgrade(
                            core_data, UPGRADE_VERSIONS[core_file], metadata=self.raw_data
                        )

        if upgraded_data is None:
            logging.info(f"Upgrader for {core_file} returned None, dropping file")
            return None

        # Metadata validation below validates every core model again. Keep the
        # standalone-core validation path, but avoid the duplicate round-trip
        # when full metadata validation is enabled.
        if self.skip_metadata_validation or core_file == "data_description" or (
            core_file == "processing" and upgraded_data.get("dependency_graph") is not None
        ):
            return self._try_validate(core_file, upgraded_data)
        return upgraded_data

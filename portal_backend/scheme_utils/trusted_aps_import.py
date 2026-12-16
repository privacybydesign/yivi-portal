import json
import logging
import os
import tempfile

import xmltodict  # type: ignore
from django.db import transaction
from django.utils import timezone
from dotenv import load_dotenv  # type: ignore

from portal_backend.models.models import (
    AttestationProvider,
    Credential,
    CredentialAttribute,
    TrustModel,
    YiviTrustModelEnv,
)
from portal_backend.scheme_utils import import_utils
from portal_backend.scheme_utils.demo_credential_values import DEMO_CREDENTIAL_VALUES


class TrustedApsImportError(Exception):
    """Raised when importing trusted attestation providers fails."""


logger = logging.getLogger(__name__)
CONFIG_FILE = "/app/config.json"
load_dotenv()


def convert_xml_to_json(repo_path: str, json_path: str) -> None:
    try:
        all_APs_dict = {}

        logger.info(f"Looking for Attestation Providers in {repo_path}")

        for ap_dir in find_ap_directories(repo_path):
            ap_data = process_ap_directory(repo_path, ap_dir)
            if ap_data:
                all_APs_dict[ap_dir] = ap_data

        write_aps_to_json(all_APs_dict, json_path)

        if not all_APs_dict:
            raise TrustedApsImportError("No Attestation Providers found")

        logger.info(f"Found {len(all_APs_dict)} Attestation Providers.")

    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(f"Error converting XML to JSON: {e}")


def find_ap_directories(repo_path: str) -> list[str]:
    directories = []
    for _, dirs, _ in os.walk(repo_path):
        directories.extend(dirs)
        break
    return directories


def process_ap_directory(repo_path: str, ap_dir: str) -> dict | None:
    ap_xml_path = f"{repo_path}/{ap_dir}/description.xml"

    if not os.path.isfile(ap_xml_path):
        return None

    logger.debug(f"Found description.xml for AP {ap_dir}")

    with open(ap_xml_path) as f:
        ap_data = xmltodict.parse(f.read())

    logo_path = f"{repo_path}/{ap_dir}/logo.png"
    if not os.path.isfile(logo_path):
        raise TrustedApsImportError(f"No logo found for {ap_dir}")

    ap_data["logo_path"] = os.path.abspath(logo_path)

    issues_dir = os.path.join(repo_path, ap_dir, "Issues")
    if not os.path.isdir(issues_dir):
        issues_dir = os.path.join(repo_path, ap_dir, "issues")

    credentials = {}
    if os.path.isdir(issues_dir):
        for cred_id in os.listdir(issues_dir):
            cred_desc = os.path.join(issues_dir, cred_id, "description.xml")
            if not os.path.isfile(cred_desc):
                continue
            with open(cred_desc) as cred_file:
                credentials[cred_id] = xmltodict.parse(cred_file.read())
    ap_data["credentials"] = credentials

    return ap_data


def write_aps_to_json(all_APs_dict: dict, json_path: str) -> None:
    with open(json_path, "w", encoding="utf-8") as all_APs_json:
        all_APs_json.write(
            json.dumps(all_APs_dict, indent=4, sort_keys=True, ensure_ascii=False)
        )


class APFields:
    def __init__(self, all_APs_dict: dict, AP: str) -> None:
        self.all_APs_dict = all_APs_dict
        self.AP = AP

        try:
            self.slug = self.AP
            self.version = self.all_APs_dict[self.AP]["Issuer"]["@version"]
            self.name_en = self.all_APs_dict[self.AP]["Issuer"]["Name"]["en"]
            self.name_nl = self.all_APs_dict[self.AP]["Issuer"]["Name"]["nl"]
            self.shortname_en = self.all_APs_dict[self.AP]["Issuer"]["ShortName"]["en"]
            self.shortname_nl = self.all_APs_dict[self.AP]["Issuer"]["ShortName"]["nl"]
            self.contact_email = self.all_APs_dict[self.AP]["Issuer"]["ContactEMail"]
            self.contact_address = self.all_APs_dict[self.AP]["Issuer"][
                "ContactAddress"
            ]
            self.deprecated_since = import_utils.normalize_deprecated_since(
                self.all_APs_dict[self.AP]["Issuer"].get("DeprecatedSince", None)
            )
            self.logo_path = self.all_APs_dict[self.AP]["logo_path"]
            self.credentials = self.all_APs_dict[self.AP].get("credentials", {})

        except Exception as e:  # noqa: BLE001
            raise TrustedApsImportError(f"Error extracting fields from issuer: {e}")


class CredentialFields:

    def __init__(
        self,
        credential_dict: dict,
        apfields: APFields,
    ) -> None:
        try:
            spec = credential_dict.get("IssueSpecification", {})
            self.credential_id = spec.get("CredentialID")
            name = spec.get("Name", {})
            self.name_en = name.get("en")
            self.name_nl = name.get("nl")
            shortname = spec.get("ShortName", {})
            self.shortname_en = shortname.get("en")
            self.shortname_nl = shortname.get("nl")
            self.description_en = spec.get("Description", {}).get("en")
            self.description_nl = spec.get("Description", {}).get("nl")
            self.should_be_singleton = (
                spec.get("ShouldBeSingleton", "").lower() == "true"
            )
            self.issue_url = None
            issue_url = spec.get("IssueURL")
            if isinstance(issue_url, dict):
                self.issue_url = issue_url.get("en") or issue_url.get("nl")
            else:
                self.issue_url = issue_url

            if apfields.deprecated_since:
                self.deprecated_since = apfields.deprecated_since
            else:
                self.deprecated_since = import_utils.normalize_deprecated_since(
                    spec.get("DeprecatedSince", None)
                )

            attributes = spec.get("Attributes", {}).get("Attribute", [])

            if isinstance(attributes, list):
                self.attributes = attributes
            else:
                self.attributes = [attributes]
        except Exception as e:  # noqa: BLE001
            raise TrustedApsImportError(f"Error extracting fields from credential: {e}")


def create_ap(
    org: import_utils.Organization,
    yivi_tme: import_utils.YiviTrustModelEnv,
    apfields: APFields,
    environment,
) -> AttestationProvider:
    try:
        ap, ap_created = AttestationProvider.objects.update_or_create(
            organization=org,
            yivi_tme=yivi_tme,
            defaults={
                "version": apfields.version,
                "shortname_en": apfields.shortname_en,
                "shortname_nl": apfields.shortname_nl,
                "contact_email": apfields.contact_email,
                "contact_address": apfields.contact_address,
                "ready": True,
                "reviewed_accepted": True,
                "published": True,
                "ap_slug": apfields.slug,  # running in different environments we will have same slug in different environments so I made it unique per environment
                "deprecated_since": apfields.deprecated_since,
            },
        )

        if ap_created:
            ap.published_at = timezone.now()
            ap.ready_at = timezone.now()
            ap.reviewed_at = timezone.now()
            ap.created_at = timezone.now()
            ap.save()

        logger.info(
            f"{'Created' if ap_created else 'Updated'} Attestation Provider: {apfields.slug} in environment {environment}"
        )

        return ap
    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(f"Error creating Attestation Provider for {apfields.slug}: {e}")


def create_credential(
    ap: AttestationProvider, cfields: CredentialFields, environment: str
) -> Credential:
    try:
        credential, created = Credential.objects.update_or_create(
            attestation_provider=ap,
            credential_id=cfields.credential_id,
            defaults={
                "name_en": cfields.name_en,
                "name_nl": cfields.name_nl,
                "shortname_en": cfields.shortname_en,
                "shortname_nl": cfields.shortname_nl,
                "description_en": cfields.description_en,
                "description_nl": cfields.description_nl,
                "issue_url": cfields.issue_url,
                "should_be_singleton": cfields.should_be_singleton,
                "deprecated_since": cfields.deprecated_since,
            },
        )

        logger.info(
            f"{'Created' if created else 'Updated'} Credential {cfields.credential_id} for AP {ap.organization.slug} in environment {environment}"
        )

        return credential
    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(f"Error creating credential {cfields.credential_id}: {e}")


def create_credential_attributes(
    credential: Credential, cfields: CredentialFields, environment: str
) -> None:
    seen_attribute_names = set()

    # Curated demo values that pre-fill the demo-issuance form, keyed by attribute id.
    # Only applied for the demo environment; other environments keep demo_value="".
    demo_values = {}
    if environment == "demo":
        cred_key = f"{credential.attestation_provider.organization.slug}.{credential.credential_id}"
        demo_values = DEMO_CREDENTIAL_VALUES.get(cred_key, {})

    for attr in cfields.attributes:
        try:
            if not attr.get("Name"):  # Skipping incomplete attributes
                logger.warning(
                    f"Skipping unnamed attribute in credential {credential.credential_id}"
                )
                continue

            name = attr.get("Name", {})
            desc = attr.get("Description", {})
            optional = attr.get("@optional") == "true"

            name_en = name.get("en") or name.get("nl")
            seen_attribute_names.add(name_en)

            defaults = {
                "credential_attribute_tag": attr.get("@id"),
                "name_nl": name.get("nl") or name.get("en"),
                "description_en": desc.get("en") or "No description provided",
                "description_nl": desc.get("nl") or "No description provided",
                "optional": optional,
            }
            if environment == "demo":
                defaults["demo_value"] = demo_values.get(attr.get("@id"), "")

            CredentialAttribute.objects.update_or_create(
                credential=credential,
                name_en=name_en,  # fallback for irma-demo scheme missing attribute names
                defaults=defaults,
            )
        except Exception as e:  # noqa: BLE001
            raise TrustedApsImportError(
                f"Error creating attribute for credential {credential.credential_id}: {e}"
            )

    # Delete attributes that no longer exist in the source scheme
    removed_attributes = credential.attributes.exclude(name_en__in=seen_attribute_names)
    for attr in removed_attributes:
        logger.info(
            f"Deleting attribute '{attr.name_en}' from credential {credential.credential_id} in environment {environment} - no longer in source scheme"
        )
    removed_attributes.delete()


def get_scheme_description(scheme_description_xml: str) -> dict:
    try:
        with open(scheme_description_xml, "r", encoding="utf-8") as f:
            return xmltodict.parse(f.read())
    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(
            f"Failed to parse scheme description at {scheme_description_xml}: {e}"
        )


def create_update_trust_model_env(
    environment: str,
    data: dict,
) -> YiviTrustModelEnv:
    try:
        scheme = data.get("SchemeManager", {})

        if not scheme:
            raise ValueError("Missing 'SchemeManager' in scheme description data")
        trust_model, _ = TrustModel.objects.get_or_create(
            name__iexact="Yivi",
            defaults={
                "name": "Yivi",
                "description": "Yivi Trust Model",
                "eudi_compliant": False,
            },
        )

        yivi_tme, created = YiviTrustModelEnv.objects.update_or_create(
            trust_model=trust_model,
            environment=environment,
            defaults={
                "scheme_id": scheme.get("Id"),
                "url": scheme.get("Url"),
                "name_en": scheme.get("Name").get("en"),
                "name_nl": scheme.get("Name").get("nl"),
                "description_en": scheme.get("Description").get("en"),
                "description_nl": scheme.get("Description").get("nl"),
                "minimum_android_version": scheme.get("MinimumAppVersion", {}).get(
                    "Android"
                ),
                "minimum_ios_version": scheme.get("MinimumAppVersion", {}).get("iOS"),
                "keyshare_server": scheme.get("KeyshareServer"),
                "keyshare_website": scheme.get("KeyshareWebsite"),
                "keyshare_attribute": scheme.get("KeyshareAttribute"),
                "timestamp_server": scheme.get("TimestampServer"),
                "contact_website": scheme.get("Contact"),
            },
        )

        logger.info(
            f"{'Created' if created else 'Updated'} YiviTrustModelEnv for {environment}"
        )
        return yivi_tme

    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(f"Failed to create/update YiviTrustModelEnv: {e}")


def get_trust_model_env(environment: str) -> YiviTrustModelEnv:
    try:
        yivi_tme = YiviTrustModelEnv.objects.get(environment=environment)
        return yivi_tme
    except YiviTrustModelEnv.DoesNotExist:
        raise TrustedApsImportError(
            f"YiviTrustModelEnv for environment '{environment}' does not exist"
        )


def create_update_APs(environment: str, json_path: str) -> None:
    with open(json_path, "r", encoding="utf-8") as f:
        all_APs_dict = json.load(f)
        yivi_tme = get_trust_model_env(environment)

        for AP in all_APs_dict:
            try:
                with transaction.atomic():  # using atomic per AP makes sure only AP with bad data will not be created/updated
                    apfields = APFields(all_APs_dict, AP)
                    org = import_utils.create_org(
                        slug=apfields.slug,
                        name_en=apfields.name_en,
                        name_nl=apfields.name_nl,
                        logo_path=apfields.logo_path,
                    )

                    ap = create_ap(
                        org,
                        yivi_tme,
                        apfields,
                        environment=environment,
                    )

                    for cred_dict in apfields.credentials.values():
                        cfields = CredentialFields(cred_dict, apfields)
                        credential = create_credential(ap, cfields, environment)
                        create_credential_attributes(credential, cfields, environment)
            except Exception as e:
                logger.error(f"Failed to process Attestation Provider {AP}: {e}")
                raise

        logger.info(f"Found {len(all_APs_dict)} Attestation Providers in the JSON.")


def import_aps(config_file=CONFIG_FILE) -> None:
    try:
        load_dotenv()
        config = import_utils.load_config(config_file)
        environments = ["production", "staging", "demo"]
        # A fresh folder per run: the admin button runs this as uwsgi's `nobody`,
        # which cannot write under /app, and two runs must not share files.
        with tempfile.TemporaryDirectory() as downloads:
            json_path = f"{downloads}/all-APs.json"
            for env in environments:
                repo_url = config["AP"]["environments"][env]["repo-url"]
                repo_name = config["AP"]["environments"][env]["name"]
                branch = config["AP"]["environments"][env]["branch"]
                import_utils.download_extract_repo(repo_url, repo_name, downloads)
                repo_path = f"{downloads}/{repo_name}-{branch}"
                scheme_desc = get_scheme_description(f"{repo_path}/description.xml")
                create_update_trust_model_env(
                    env,
                    scheme_desc,
                )
                convert_xml_to_json(repo_path, json_path)
                create_update_APs(env, json_path)

    except Exception as e:  # noqa: BLE001
        raise TrustedApsImportError(f"Failed to import Attestation Providers: {e}")

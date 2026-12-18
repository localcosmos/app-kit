"""
import_beachexplorer_nature_guide
----------------------------------
Imports a BeachExplorer polytomous identification key into a NatureGuide.

Source: PostgreSQL database inside a Docker container (exposed port required).
Mode:   Each parent node gets one DescriptiveTextAndImages MatrixFilter.
        Each child's statement becomes a MatrixFilterSpace; its image (fetched
        from --image-base-url/<filename>) is attached to that space.
        Species leaf results from be_species_tree_branch are added as 'result' nodes.

Usage example:
    python manage.py import_beachexplorer_nature_guide \
        --legacy-host localhost --legacy-port 5433 --legacy-name beachex \
        --legacy-user postgres --legacy-password secret \
        --image-base-url "https://example.com/uploads/species" \
        --schema mytenant \
        --name "BeachExplorer Key" \
        --language de \
        --user-id 1

    # Import without fetching or attaching images
    python manage.py import_beachexplorer_nature_guide \
        --legacy-host localhost --legacy-port 5433 --legacy-name beachex \
        --legacy-user postgres --legacy-password secret \
        --schema mytenant \
        --name "BeachExplorer Key" \
        --language de \
        --no-images

    # Dry-run (env vars): LEGACY_DB_HOST=... LEGACY_DB_NAME=... python manage.py \
    #     import_beachexplorer_nature_guide --schema mytenant --dry-run
"""

import hashlib
import os
import re
import time
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import psycopg2
import psycopg2.extras
import requests

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django_tenants.utils import schema_context

from app_kit.features.nature_guides.definitions import TEXT_LENGTH_RESTRICTIONS
from app_kit.features.nature_guides.models import (
    IDENTIFICATION_MODE_POLYTOMOUS,
    ChildrenCacheManager,
    MatrixFilter,
    MatrixFilterSpace,
    MetaNode,
    NatureGuide,
    NatureGuidesTaxonTree,
    NodeFilterSpace,
)
from app_kit.features.object_classes.models import ObjectClass
from app_kit.models import ContentImage, ImageStore
from content_licencing.models import ContentLicenceRegistry
from localcosmos_server.management.commands.beachexplorer_mapping import TAXA_MAP
from taxonomy.lazy import LazyTaxon
from taxonomy.models import TaxonomyModelRouter

User = get_user_model()


# ---------------------------------------------------------------------------
# SQL helpers
# ---------------------------------------------------------------------------

_SQL_BRANCHES = """
    SELECT
        bt.id,
        bt.isentrypoint,
        btt.title,
        btt.statement,
        btt.textnode
    FROM be_tree_branch bt
    LEFT JOIN be_tree_branch_translations btt
        ON btt.translatable_id = bt.id AND btt.locale = %(lang)s
    WHERE bt.deletedat IS NULL
"""

_SQL_RELATIONS = """
    SELECT parent_id, branch_id, levelsort
    FROM be_tree_branch_relation
    WHERE deletedat IS NULL
    ORDER BY parent_id, levelsort
"""

# First image file per branch, via be_tree_branch_relation_file.
# Images are stored on the relation (parent→child edge), not on the branch node
# itself, so we join through be_tree_branch_relation.  When a branch appears
# under multiple parents, we pick the image from the earliest relation (lowest
# btr.id) and lowest file_id as a deterministic tiebreaker.
_SQL_NODE_IMAGES = """
    SELECT DISTINCT ON (btr.branch_id)
        btr.branch_id,
        COALESCE(
            bfh.filename || COALESCE(substring(pf.filename from '\.[^.]*$'), ''),
            pf.filename
        ) AS filename,
        pf.license_id,
        pf.copyrightowner,
        pf.author,
        pf.sourceurl
    FROM be_tree_branch_relation btr
    JOIN be_tree_branch_relation_file btrf
        ON btrf.tree_branch_relation_id = btr.id
    JOIN pd_file pf ON pf.id = btrf.file_id
    LEFT JOIN be_file_hash bfh ON bfh.file_id = pf.id AND bfh.deletedat IS NULL
    WHERE btr.deletedat IS NULL
    ORDER BY btr.branch_id, btr.id, btrf.file_id
"""

_SQL_SPECIES = """
    SELECT
        bstb.tree_brach_id AS branch_id,
        bstb.position,
        COALESCE(bst.name, bs.sciencename) AS display_name,
        bst.statement,
        bs.sciencename,
        COALESCE(
            bfh.filename || COALESCE(substring(pf.filename from '\.[^.]*$'), ''),
            pf.filename
        ) AS image_filename,
        pf.copyrightowner AS image_copyrightowner,
        pf.author AS image_author,
        pf.sourceurl AS image_sourceurl,
        pf.license_id AS image_license_id
    FROM be_species_tree_branch bstb
    JOIN be_species bs ON bs.id = bstb.species_id
    LEFT JOIN be_species_translation bst
        ON bst.translatable_id = bs.id AND bst.locale = %(lang)s
    LEFT JOIN pd_file pf ON pf.id = bs.tree_branch_image
    LEFT JOIN be_file_hash bfh ON bfh.file_id = pf.id AND bfh.deletedat IS NULL
    WHERE bs.deletedat IS NULL
    ORDER BY bstb.tree_brach_id, bstb.position
"""

# Extensions tried (in order) when a DB filename has no extension.
_IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp')


def _url_encode_filename(filename):
    """Percent-encode a filename for use in a URL path.

    Normalises to NFC first so that umlauts and other composed characters
    (e.g. ö → U+00F6) are encoded as their single UTF-8 codepoint (%C3%B6)
    rather than as a decomposed base letter + combining mark (o%CC%88).
    """
    return quote(unicodedata.normalize('NFC', filename), safe='/')


# ---------------------------------------------------------------------------
# Licence mapping  (pd_license.id  →  content_licencing short_name + version)
# ---------------------------------------------------------------------------
# GFDL dual-licensed entries are mapped to their CC component.
# None covers files where pd_file.license_id IS NULL.
# Any id not listed falls back to the --licence / --licence-version CLI args.

LICENCE_MAP = {
    None: ('All Rights Reserved', '1.0'),
    16:   ('CC BY-NC',    '3.0'),
    17:   ('CC BY-SA',    '3.0'),
    18:   ('CC0',         '1.0'),   # "C0" in DB is CC0
    19:   ('CC BY-SA',    '2.0'),
    20:   ('CC BY-SA',    '3.0'),   # GFDL; cc-by-sa 3.0
    21:   ('CC BY-SA',    '3.0'),   # GFDL; cc-by-sa 3.0/2.5/2.0/1.0
    22:   ('CC BY-SA',    '3.0'),   # GFDL; cc-by-sa 3.0/2.5
    23:   ('CC BY-SA',    '2.5'),
    24:   ('CC BY-SA',    '2.5'),   # GFDL; cc-by-sa 2.5
    25:   ('CC BY-SA',    '3.0'),   # cc-by-sa 3.0/2.5 → highest
    26:   ('CC BY-NC-SA', '3.0'),
    27:   ('CC BY',       '2.0'),
    28:   ('CC BY-SA',    '4.0'),
    29:   ('CC BY',       '3.0'),
    31:   ('CC BY-NC',    '3.0'),   # cc-by-nc (no version) → 3.0
    32:   ('CC BY-SA',    '2.0'),   # cc-ba-sy 2.0 (typo for cc-by-sa)
}

# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------

class Command(BaseCommand):
    help = 'Import a BeachExplorer identification key as a polytomous NatureGuide'

    def add_arguments(self, parser):
        parser.add_argument(
            '--legacy-host',
            default=os.environ.get('LEGACY_DB_HOST'),
            help='Legacy PostgreSQL host/service name (for Docker Compose, usually the service name).',
        )
        parser.add_argument(
            '--legacy-port',
            type=int,
            default=int(os.environ.get('LEGACY_DB_PORT', '5432')),
            help='Legacy PostgreSQL port. Default: 5432',
        )
        parser.add_argument(
            '--legacy-name',
            default=os.environ.get('LEGACY_DB_NAME'),
            help='Legacy PostgreSQL database name.',
        )
        parser.add_argument(
            '--legacy-user',
            default=os.environ.get('LEGACY_DB_USER'),
            help='Legacy PostgreSQL user.',
        )
        parser.add_argument(
            '--legacy-password',
            default=os.environ.get('LEGACY_DB_PASSWORD'),
            help='Legacy PostgreSQL password.',
        )
        parser.add_argument(
            '--legacy-sslmode',
            default=os.environ.get('LEGACY_DB_SSLMODE'),
            help='Optional PostgreSQL sslmode for legacy DB connection.',
        )
        parser.add_argument(
            '--image-base-url', default=None,
            help='Base URL prepended to pd_file.filename, e.g. https://example.com/uploads (not needed for --dry-run)',
        )
        parser.add_argument(
            '--schema', required=True,
            help='Target tenant schema name',
        )
        parser.add_argument(
            '--name', default=None,
            help='Display name for the new NatureGuide (not needed for --dry-run)',
        )
        parser.add_argument(
            '--language', default='de',
            help='Locale code used to pick translations (default: de)',
        )
        parser.add_argument(
            '--user-id', default=None, type=int,
            help='PK of the user who will own uploaded ImageStore entries (not needed for --dry-run)',
        )
        parser.add_argument(
            '--licence', default='All Rights Reserved',
            help='Licence short name applied to all imported images (default: All Rights Reserved)',
        )
        parser.add_argument(
            '--licence-version', default='1.0',
            help='Licence version applied to all imported images (default: 1.0)',
        )
        parser.add_argument(
            '--no-images', action='store_true',
            help='Skip fetching and attaching imported images. Does not require --image-base-url or --user-id.',
        )
        parser.add_argument(
            '--guide-id', default=None, type=int,
            help=(
                'PK of an existing NatureGuide to update (re-run / fix mode). '
                'Skips guide creation; only creates missing nodes and fixes '
                'species DTAI statements. --name is optional in this mode.'
            ),
        )
        parser.add_argument(
            '--fix-licences', action='store_true',
            help=(
                'Fix image licences on an already-imported guide using LICENCE_MAP. '
                'Requires --guide-id and --user-id. Does not re-fetch images.'
            ),
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Check taxon resolution and overlength node names without writing to the database',
        )
        parser.add_argument(
            '--image-check-timeout', type=float, default=10.0,
            help='Timeout in seconds for dry-run image URL checks (HEAD/GET). Default: 10',
        )
        parser.add_argument(
            '--image-check-max-retry-wait', type=int, default=15,
            help='Maximum wait in seconds for Retry-After during dry-run image checks. Default: 15',
        )

    # ------------------------------------------------------------------

    def handle(self, *args, **options):
        schema = options['schema']
        lang = options['language']
        dry_run = options['dry_run']
        no_images = options['no_images']
        self._no_images = no_images
        self._images_attempted = 0
        self._images_attached = 0
        self._http = requests.Session()
        self._image_check_timeout = options['image_check_timeout']
        self._image_check_max_retry_wait = options['image_check_max_retry_wait']

        legacy_db_config = self._get_legacy_db_config(options)
        be_conn = self._connect_legacy_db(legacy_db_config)
        self.stdout.write(
            f"Connected to legacy DB {legacy_db_config['host']}:{legacy_db_config['port']}/{legacy_db_config['dbname']}"
        )

        if dry_run:
            image_base_url = options['image_base_url'].rstrip('/') if options['image_base_url'] else None
            guide_id = options.get('guide_id')
            with schema_context(schema):
                self._run_dry_run(be_conn, lang, image_base_url, guide_id=guide_id)
            be_conn.close()
            self._http.close()
            return

        if options.get('fix_licences'):
            guide_id = options.get('guide_id')
            user_id = options['user_id']
            if not guide_id:
                raise CommandError('--fix-licences requires --guide-id')
            if user_id is None:
                raise CommandError('--fix-licences requires --user-id')
            self._licence = options['licence']
            self._licence_version = options['licence_version']
            with schema_context(schema):
                try:
                    user = User.objects.get(pk=user_id)
                except User.DoesNotExist:
                    raise CommandError(f'No user with id={user_id} in schema "{schema}"')
                self._fix_image_licences(be_conn, lang, guide_id, user)
            be_conn.close()
            self._http.close()
            self.stdout.write(self.style.SUCCESS('Licence fix complete.'))
            return

        if not options['name'] and not options.get('guide_id'):
            raise CommandError('--name is required for import (omit only with --dry-run or --guide-id)')
        if options['user_id'] is None and not no_images:
            raise CommandError('--user-id is required for import (omit only with --dry-run or --no-images)')
        if not options['image_base_url'] and not no_images:
            raise CommandError('--image-base-url is required for import (omit only with --dry-run or --no-images)')

        image_base_url = options['image_base_url'].rstrip('/') if options['image_base_url'] else None
        guide_name = options['name']
        guide_id = options.get('guide_id')
        user_id = options['user_id']
        self._licence = options['licence']
        self._licence_version = options['licence_version']

        with schema_context(schema):
            user = None
            if not no_images:
                try:
                    user = User.objects.get(pk=user_id)
                except User.DoesNotExist:
                    raise CommandError(f'No user with id={user_id} in schema "{schema}"')

            self._run_import(be_conn, image_base_url, guide_name, lang, user, guide_id=guide_id)

        be_conn.close()
        self._http.close()
        self.stdout.write(self.style.SUCCESS('Import complete.'))

    def _get_legacy_db_config(self, options):
        config = {
            'host': options.get('legacy_host'),
            'port': options.get('legacy_port'),
            'dbname': options.get('legacy_name'),
            'user': options.get('legacy_user'),
            'password': options.get('legacy_password'),
            'sslmode': options.get('legacy_sslmode'),
        }
        missing = [k for k in ['host', 'port', 'dbname', 'user', 'password'] if not config.get(k)]
        if missing:
            raise CommandError(
                'Missing legacy DB connection settings: '
                f'{", ".join(missing)}. Provide --legacy-* arguments or LEGACY_DB_* env vars.'
            )
        return config

    def _connect_legacy_db(self, legacy_db_config):
        connect_kwargs = {
            'host': legacy_db_config['host'],
            'port': legacy_db_config['port'],
            'dbname': legacy_db_config['dbname'],
            'user': legacy_db_config['user'],
            'password': legacy_db_config['password'],
            'connect_timeout': 10,
        }
        if legacy_db_config.get('sslmode'):
            connect_kwargs['sslmode'] = legacy_db_config['sslmode']
        try:
            return psycopg2.connect(**connect_kwargs)
        except psycopg2.OperationalError as exc:
            raise CommandError(f'Cannot connect to legacy database: {exc}') from exc

    # ------------------------------------------------------------------

    def _run_import(self, be_conn, image_base_url, guide_name, lang, user, guide_id=None):
        cur = be_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

        cur.execute(_SQL_BRANCHES, {'lang': lang})
        raw_branches = {row['id']: dict(row) for row in cur.fetchall()}

        cur.execute(_SQL_RELATIONS)
        relations_by_parent = defaultdict(list)
        for row in cur.fetchall():
            rel = dict(row)
            relations_by_parent[rel['parent_id']].append(rel)

        cur.execute(_SQL_NODE_IMAGES)
        node_images = {
            row['branch_id']: {
                'filename': row['filename'],
                'license_id': row['license_id'],
                'copyrightowner': row['copyrightowner'],
                'author': row['author'],
                'sourceurl': row['sourceurl'],
            }
            for row in cur.fetchall()
            if row['filename']
        }

        cur.execute(_SQL_SPECIES, {'lang': lang})
        species_by_branch = defaultdict(list)
        for row in cur.fetchall():
            species_by_branch[row['branch_id']].append(dict(row))

        cur.close()

        root_be_id = self._find_root(raw_branches)
        self.stdout.write(f'Root branch id: {root_be_id}')

        if guide_id is not None:
            try:
                ng = NatureGuide.objects.get(pk=guide_id)
            except NatureGuide.DoesNotExist:
                raise CommandError(f'No NatureGuide with pk={guide_id}')
            root_node = ng.root_node
            self.stdout.write(
                f'Using existing NatureGuide "{ng}" (pk={ng.pk}) — re-run / fix mode'
            )
        else:
            # Create NatureGuide; NatureGuideManager.create() also creates the root MetaNode/TaxonTree
            ng = NatureGuide.objects.create(guide_name, lang)
            root_node = ng.root_node

            root_data = raw_branches[root_be_id]
            root_node.meta_node.name = self._truncate_text(
                root_data.get('title') or guide_name,
                TEXT_LENGTH_RESTRICTIONS['MetaNode']['name'],
                f'root branch "{root_be_id}" title',
            )
            if root_data.get('textnode'):
                root_node.meta_node.description = root_data['textnode']
            root_node.meta_node.save()

            self.stdout.write(f'Created NatureGuide "{ng}" (pk={ng.pk})')

        branch_nodes_by_be_id = {
            root_be_id: root_node,
        }

        # BFS: (app-kit parent node, BeachEx branch id, ancestry branch ids)
        queue = deque([(root_node, root_be_id, {root_be_id})])

        while queue:
            parent_ng_node, parent_be_id, ancestry = queue.popleft()

            branch_children = sorted(
                relations_by_parent.get(parent_be_id, []),
                key=lambda r: r['levelsort'],
            )
            species_children = species_by_branch.get(parent_be_id, [])

            if not branch_children and not species_children:
                continue

            # Mark parent as polytomous and persist before creating the MatrixFilter
            # (ChildrenCacheManager reads identification_mode from meta_node.settings)
            parent_ng_node.meta_node.add_setting('identification_mode', IDENTIFICATION_MODE_POLYTOMOUS)
            parent_ng_node.meta_node.save()

            mf, _mf_created = MatrixFilter.objects.get_or_create(
                meta_node=parent_ng_node.meta_node,
                filter_type='DescriptiveTextAndImagesFilter',
                defaults={'name': 'Merkmale', 'position': 0},
            )

            position = 0

            for rel in branch_children:
                child_be_id = rel['branch_id']
                if child_be_id not in raw_branches:
                    self.stdout.write(
                        self.style.WARNING(f'  Branch {child_be_id} not in branches, skipping')
                    )
                    continue
                if child_be_id in ancestry:
                    self.stdout.write(
                        self.style.WARNING(
                            f'  Cycle detected in branch relations ({parent_be_id} -> {child_be_id}), skipping'
                        )
                    )
                    continue

                if child_be_id in branch_nodes_by_be_id:
                    self.stdout.write(
                        self.style.WARNING(
                            f'  Reused branch relation ({parent_be_id} -> {child_be_id}), skipping'
                        )
                    )
                    continue

                child_data = raw_branches[child_be_id]
                child_ng_node = self._create_branch_node(
                    ng, parent_ng_node, child_data, position, mf,
                    image_base_url, node_images, user,
                )
                branch_nodes_by_be_id[child_be_id] = child_ng_node
                queue.append((child_ng_node, child_be_id, ancestry | {child_be_id}))
                position += 1

            for sp in species_children:
                self._create_species_node(
                    ng, parent_ng_node, sp, position, mf, image_base_url, user,
                )
                position += 1

            # Rebuild cache once for this parent after all children and spaces are linked;
            # this correctly sets identification_mode and all NodeFilterSpace data.
            ChildrenCacheManager(parent_ng_node.meta_node).rebuild_cache()

        if not self._no_images:
            self._verify_images(ng, node_images, species_by_branch)

    # ------------------------------------------------------------------

    def _create_branch_node(self, ng, parent_ng_node, child_data, position, mf,
                            image_base_url, node_images, user):
        # In re-run mode, return an existing node instead of creating a duplicate.
        existing_mfs = MatrixFilterSpace.objects.filter(
            matrix_filter__meta_node__nature_guide=ng,
            additional_information__be_id=child_data['id'],
        ).first()
        if existing_mfs:
            nfs = NodeFilterSpace.objects.filter(
                values=existing_mfs
            ).select_related('node').first()
            if nfs:
                self.stdout.write(
                    f'  ~ node exists "{child_data.get("title")}" (be_id={child_data["id"]})'
                )
                return nfs.node

        title = self._truncate_text(
            child_data.get('title') or '',
            TEXT_LENGTH_RESTRICTIONS['MetaNode']['name'],
            f'branch "{child_data["id"]}" title',
        )
        statement = child_data.get('statement') or title or str(child_data['id'])

        child_meta_node = MetaNode(
            nature_guide=ng,
            name=title or None,
            node_type='node',
            description=child_data.get('textnode') or None,
        )
        child_meta_node.save()

        child_ng_node = NatureGuidesTaxonTree(
            nature_guide=ng,
            meta_node=child_meta_node,
            position=position,
        )
        child_ng_node.save(parent_ng_node)

        mfs = self._create_filter_space(mf, statement, position)
        mfs.additional_information = {'be_id': child_data['id']}
        mfs.save(update_fields=['additional_information'])

        if not self._no_images:
            img = node_images.get(child_data['id'])
            if img:
                self._attach_image(image_base_url, img['filename'], user, mfs,
                                   license_id=img['license_id'],
                                   copyrightowner=img['copyrightowner'],
                                   author=img['author'],
                                   sourceurl=img['sourceurl'])

        self._link_node_to_space(child_ng_node, mf, mfs)

        self.stdout.write(f'  + node "{title}" (be_id={child_data["id"]})')
        return child_ng_node

    def _create_species_node(self, ng, parent_ng_node, sp, position, mf,
                             image_base_url, user):
        base_display_name = sp.get('display_name') or sp.get('sciencename') or 'Unknown'
        display_name = self._truncate_text(
            base_display_name,
            TEXT_LENGTH_RESTRICTIONS['MetaNode']['name'],
            f'species "{sp.get("sciencename") or "unknown"}" display_name',
        )
        statement = sp.get('statement') or display_name

        # In re-run mode: fix statement on existing node instead of creating a duplicate.
        existing_mfs = MatrixFilterSpace.objects.filter(
            matrix_filter__meta_node__nature_guide=ng,
            additional_information__be_branch_id=sp['branch_id'],
            additional_information__be_position=sp['position'],
        ).first()
        if existing_mfs:
            if existing_mfs.encoded_space != statement:
                old_statement = existing_mfs.encoded_space
                existing_mfs.encoded_space = statement
                existing_mfs.save(old_encoded_space=old_statement)
                self.stdout.write(
                    f'  ~ fixed statement for "{display_name}": '
                    f'"{old_statement}" → "{statement}"'
                )
            else:
                self.stdout.write(f'  ~ result exists "{display_name}" (statement ok)')
            return

        result_meta_node = MetaNode(
            nature_guide=ng,
            name=display_name,
            node_type='result',
        )

        resolution = self._resolve_taxon(sp.get('sciencename'))
        resolved_taxon = resolution.get('taxon')
        if resolution['status'] in ('not_found', 'mapped_missing'):
            self.stdout.write(self.style.WARNING(f'    Taxon not found: "{sp.get("sciencename")}"'))

        if resolved_taxon:
            result_meta_node.set_taxon(LazyTaxon(instance=resolved_taxon))

        mapped_morphotype = resolution.get('morphotype')
        has_assigned_morphotype = False
        if mapped_morphotype:
            morphotype_obj = self._find_morphotype(mapped_morphotype)
            if morphotype_obj:
                result_meta_node.morphotype = morphotype_obj
                has_assigned_morphotype = True
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f'    Morphotype not found for "{sp.get("sciencename") or "unknown"}": "{mapped_morphotype}"'
                    )
                )

        mapped_object_class = resolution.get('object_class')
        has_assigned_object_class = False
        if mapped_object_class:
            object_class = self._find_object_class(mapped_object_class)
            if object_class:
                result_meta_node.object_class = object_class
                has_assigned_object_class = True
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f'    Object class not found for "{sp.get("sciencename")}": "{mapped_object_class}"'
                    )
                )

        if resolved_taxon and (has_assigned_morphotype or has_assigned_object_class):
            preferred_locale_name = self._get_preferred_taxon_locale_name(resolved_taxon, language='de')
            if preferred_locale_name:
                display_name = self._truncate_text(
                    preferred_locale_name,
                    TEXT_LENGTH_RESTRICTIONS['MetaNode']['name'],
                    f'species "{sp.get("sciencename") or "unknown"}" preferred locale name',
                )
                result_meta_node.name = display_name
                statement = sp.get('statement') or display_name

        result_meta_node.save()

        result_ng_node = NatureGuidesTaxonTree(
            nature_guide=ng,
            meta_node=result_meta_node,
            position=position,
        )
        result_ng_node.save(parent_ng_node)

        mfs = self._create_filter_space(mf, statement, position)
        mfs.additional_information = {
            'be_branch_id': sp['branch_id'],
            'be_position': sp['position'],
        }
        mfs.save(update_fields=['additional_information'])

        if not self._no_images and sp.get('image_filename'):
            self._attach_image(image_base_url, sp['image_filename'], user, mfs,
                               license_id=sp.get('image_license_id'),
                               copyrightowner=sp.get('image_copyrightowner'),
                               author=sp.get('image_author'),
                               sourceurl=sp.get('image_sourceurl'))

        self._link_node_to_space(result_ng_node, mf, mfs)

        self.stdout.write(f'  + result "{display_name}"')
        return result_ng_node

    # ------------------------------------------------------------------

    def _truncate_text(self, text, max_length, label):
        if text is None:
            return None
        if len(text) <= max_length:
            return text

        truncated = text[:max_length]
        self.stdout.write(
            self.style.WARNING(
                f'  Truncated {label} to {max_length} characters: "{truncated}"'
            )
        )
        return truncated

    def _create_filter_space(self, mf, text, position):
        mfs = MatrixFilterSpace(
            matrix_filter=mf,
            encoded_space=text,
            position=position,
        )
        mfs.save()
        return mfs

    def _link_node_to_space(self, ng_node, mf, mfs):
        nfs = NodeFilterSpace(node=ng_node, matrix_filter=mf)
        nfs.save()
        nfs.values.add(mfs)

    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_taxon_name(name):
        if not name:
            return ''

        normalized = unicodedata.normalize('NFKC', name).strip().lower()
        normalized = re.sub(r'\s*/\s*', '/', normalized)
        normalized = re.sub(r'\s+', ' ', normalized)
        return normalized

    def _find_taxa_map_mapping(self, sciencename):
        if not sciencename:
            return None, None

        mapping = TAXA_MAP.get(sciencename)
        if mapping:
            return sciencename, mapping

        stripped = sciencename.strip()
        if stripped != sciencename:
            mapping = TAXA_MAP.get(stripped)
            if mapping:
                return stripped, mapping

        normalized_name = self._normalize_taxon_name(sciencename)
        if not normalized_name:
            return None, None

        if not hasattr(self, '_normalized_taxa_map'):
            normalized_taxa_map = {}
            for map_key, map_value in TAXA_MAP.items():
                normalized_key = self._normalize_taxon_name(map_key)
                if normalized_key and normalized_key not in normalized_taxa_map:
                    normalized_taxa_map[normalized_key] = (map_key, map_value)
            self._normalized_taxa_map = normalized_taxa_map

        return self._normalized_taxa_map.get(normalized_name, (None, None))

    def _resolve_taxon(self, sciencename):
        """Returns a resolution dict; does not log — callers decide what to do."""
        result = {
            'status': 'not_found',
            'taxon': None,
            'mapped_name': None,
            'morphotype': None,
            'object_class': None,
            'in_taxa_map': False,
            'in_custom_taxonomy': False,
            'mapped_in_custom_taxonomy': False,
            'taxa_map_key': None,
        }
        if not sciencename:
            return result

        models = self._get_taxonomy_models()
        taxon = models.TaxonTreeModel.objects.filter(taxon_latname=sciencename).first()
        if taxon:
            result.update(status='found', taxon=taxon, in_custom_taxonomy=True)
            return result

        map_key, mapping = self._find_taxa_map_mapping(sciencename)
        if mapping:
            result['in_taxa_map'] = True
            result['taxa_map_key'] = map_key
            result['mapped_name'] = mapping.get('new_taxon')
            result['morphotype'] = mapping.get('morphotype')
            result['object_class'] = mapping.get('object_class')
            if result['mapped_name']:
                taxon = models.TaxonTreeModel.objects.filter(
                    taxon_latname=result['mapped_name']
                ).first()
                result['taxon'] = taxon
                result['mapped_in_custom_taxonomy'] = bool(taxon)
                result['status'] = 'mapped' if taxon else 'mapped_missing'

        return result

    def _get_taxonomy_models(self):
        if not hasattr(self, '_taxonomy_models'):
            self._taxonomy_models = TaxonomyModelRouter('taxonomy.sources.custom')
        return self._taxonomy_models

    def _get_preferred_taxon_locale_name(self, taxon, language='de'):
        if not taxon:
            return None

        if not hasattr(self, '_taxon_locale_name_cache'):
            self._taxon_locale_name_cache = {}

        cache_key = (taxon.pk, language)
        if cache_key in self._taxon_locale_name_cache:
            return self._taxon_locale_name_cache[cache_key]

        models = self._get_taxonomy_models()
        locale = models.TaxonLocaleModel.objects.filter(
            taxon=taxon,
            language=language,
            preferred=True,
        ).first()

        if not locale:
            locale = models.TaxonLocaleModel.objects.filter(
                taxon=taxon,
                language=language,
            ).order_by('pk').first()

        locale_name = locale.name if locale else None
        self._taxon_locale_name_cache[cache_key] = locale_name
        return locale_name

    def _find_custom_taxon(self, sciencename):
        resolution = self._resolve_taxon(sciencename)
        if resolution['status'] == 'not_found' or resolution['status'] == 'mapped_missing':
            self.stdout.write(self.style.WARNING(f'    Taxon not found: "{sciencename}"'))
        return resolution['taxon']

    def _find_object_class(self, object_class_value):
        if not object_class_value:
            return None

        if not hasattr(self, '_object_class_cache'):
            self._object_class_cache = {}

        cache_key = object_class_value
        if cache_key in self._object_class_cache:
            return self._object_class_cache[cache_key]

        candidates = [object_class_value]
        stripped = object_class_value.strip()
        if stripped and stripped not in candidates:
            candidates.append(stripped)

        normalized_scientific_name = stripped.lower().replace(' ', '_') if stripped else None
        if normalized_scientific_name and normalized_scientific_name not in candidates:
            candidates.append(normalized_scientific_name)

        object_class = None
        for scientific_name in candidates:
            object_class = ObjectClass.objects.filter(category='object_class', scientific_name=scientific_name).order_by('pk').first()
            if object_class:
                break

        if not object_class:
            object_class = (
                ObjectClass.objects.filter(category='object_class', name__iexact=stripped).order_by('pk').first()
                if stripped else None
            )

        self._object_class_cache[cache_key] = object_class
        return object_class

    def _find_morphotype(self, morphotype_value):
        if not morphotype_value:
            return None

        if not hasattr(self, '_morphotype_cache'):
            self._morphotype_cache = {}

        cache_key = morphotype_value
        if cache_key in self._morphotype_cache:
            return self._morphotype_cache[cache_key]

        candidates = [morphotype_value]
        stripped = morphotype_value.strip()
        if stripped and stripped not in candidates:
            candidates.append(stripped)

        normalized_scientific_name = stripped.lower().replace(' ', '_') if stripped else None
        if normalized_scientific_name and normalized_scientific_name not in candidates:
            candidates.append(normalized_scientific_name)

        morphotype = None
        for scientific_name in candidates:
            morphotype = ObjectClass.objects.filter(category='morphotype', scientific_name=scientific_name).order_by('pk').first()
            if morphotype:
                break

        if not morphotype:
            morphotype = (
                ObjectClass.objects.filter(category='morphotype', name__iexact=stripped).order_by('pk').first()
                if stripped else None
            )

        self._morphotype_cache[cache_key] = morphotype
        return morphotype

    def _run_dry_run(self, be_conn, lang, image_base_url=None, guide_id=None):
        cur = be_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        cur.execute(_SQL_BRANCHES, {'lang': lang})
        raw_branches = [dict(row) for row in cur.fetchall()]
        raw_branches_by_id = {branch['id']: branch for branch in raw_branches}

        cur.execute(_SQL_RELATIONS)
        relations_by_parent = defaultdict(list)
        for row in cur.fetchall():
            relations_by_parent[row['parent_id']].append(row['branch_id'])

        cur.execute(_SQL_NODE_IMAGES)
        node_images = {
            row['branch_id']: {'filename': row['filename']}
            for row in cur.fetchall()
            if row['filename']
        }

        cur.execute(_SQL_SPECIES, {'lang': lang})
        species_rows = [dict(row) for row in cur.fetchall()]

        cur.execute("""
            SELECT DISTINCT bs.sciencename
            FROM be_species_tree_branch bstb
            JOIN be_species bs ON bs.id = bstb.species_id
            WHERE bs.deletedat IS NULL
            ORDER BY bs.sciencename
        """)
        sciencenames = [row['sciencename'] for row in cur.fetchall()]
        cur.close()

        found, mapped, mapped_missing, not_found = [], [], [], []
        verbose_details = []

        for name in sciencenames:
            r = self._resolve_taxon(name)
            verbose_details.append({
                'name': name,
                'status': r['status'],
                'in_taxa_map': r.get('in_taxa_map', False),
                'in_custom_taxonomy': r.get('in_custom_taxonomy', False),
                'mapped_name': r.get('mapped_name'),
                'morphotype': r.get('morphotype'),
                'object_class': r.get('object_class'),
                'mapped_in_custom_taxonomy': r.get('mapped_in_custom_taxonomy', False),
                'taxa_map_key': r.get('taxa_map_key'),
            })
            if r['status'] == 'found':
                found.append(name)
            elif r['status'] == 'mapped':
                mapped.append(r)
                r['original'] = name
            elif r['status'] == 'mapped_missing':
                mapped_missing.append(r)
                r['original'] = name
            else:
                not_found.append(name)

        total = len(sciencenames)
        coverage_ok = []
        coverage_missing = []
        for detail in verbose_details:
            if detail['in_custom_taxonomy'] or detail['in_taxa_map']:
                coverage_ok.append(detail['name'])
            else:
                coverage_missing.append(detail['name'])

        self.stdout.write(f'\nDry-run taxon check — {total} unique species')
        self.stdout.write('=' * 50)

        self.stdout.write('\nSpecies lookup coverage (custom taxonomy OR TAXA_MAP):')
        if not coverage_missing:
            self.stdout.write(
                self.style.SUCCESS(
                    f'  OK: all {len(coverage_ok)} species occur in custom taxonomy or TAXA_MAP.'
                )
            )
        else:
            self.stdout.write(
                self.style.ERROR(
                    f'  MISSING ({len(coverage_missing)}): these species are in neither custom taxonomy nor TAXA_MAP:'
                )
            )
            for name in coverage_missing:
                self.stdout.write(f'  - {name}')

        self.stdout.write('\nLookup details:')
        for detail in verbose_details:
            name = detail['name']
            mapping_text = 'yes' if detail['in_taxa_map'] else 'no'
            custom_text = 'yes' if detail['in_custom_taxonomy'] else 'no'
            mapped_target_text = 'n/a'
            if detail['mapped_name']:
                mapped_target_text = 'yes' if detail['mapped_in_custom_taxonomy'] else 'no'
            morphotype_assigned = 'yes' if detail.get('morphotype') else 'no'
            object_class_assigned = 'yes' if detail.get('object_class') else 'no'

            self.stdout.write(
                f"  - {name}: status={detail['status']}; TAXA_MAP={mapping_text}; "
                f"custom_taxonomy={custom_text}; mapped_target={mapped_target_text}; "
                f"morphotype_assigned={morphotype_assigned}; object_class_assigned={object_class_assigned}"
                f"{f'; mapped_name={detail['mapped_name']}' if detail['mapped_name'] else ''}"
                f"{f'; morphotype={detail['morphotype']}' if detail.get('morphotype') else ''}"
                f"{f'; object_class={detail['object_class']}' if detail.get('object_class') else ''}"
                f"{f'; map_key={detail['taxa_map_key']}' if detail['taxa_map_key'] and detail['taxa_map_key'] != name else ''}"
            )

        if found:
            self.stdout.write(self.style.SUCCESS(f'\nFOUND directly ({len(found)}):'))
            for name in found:
                self.stdout.write(f'  - {name}')

        if mapped:
            self.stdout.write(self.style.WARNING(f'\nMAPPED via TAXA_MAP ({len(mapped)}):'))
            for r in mapped:
                extras = self._format_map_extras(r)
                self.stdout.write(f'  - {r["original"]} -> {r["mapped_name"]}{extras}')

        if mapped_missing:
            self.stdout.write(self.style.ERROR(f'\nMAPPED but target missing in custom taxonomy ({len(mapped_missing)}):'))
            for r in mapped_missing:
                extras = self._format_map_extras(r)
                self.stdout.write(f'  - {r["original"]} -> {r["mapped_name"]}  [TARGET MISSING{extras}]')

        if not_found:
            self.stdout.write(self.style.ERROR(f'\nNOT FOUND ({len(not_found)}):'))
            for name in not_found:
                self.stdout.write(f'  - {name}')

        self.stdout.write(
            f'\nSummary: {len(found)} direct, {len(mapped)} mapped, '
            f'{len(mapped_missing)} mapped-missing, {len(not_found)} not found'
        )

        self.stdout.write('\nMorphotype DB validation:')
        morphotype_strings = {
            d['morphotype'] for d in verbose_details if d.get('morphotype')
        }
        if not morphotype_strings:
            self.stdout.write('  No morphotypes referenced in TAXA_MAP.')
        else:
            missing_morphotypes = []
            for m in sorted(morphotype_strings):
                if not self._find_morphotype(m):
                    missing_morphotypes.append(m)
            if missing_morphotypes:
                self.stdout.write(self.style.ERROR(f'  MISSING ({len(missing_morphotypes)}) morphotypes not found in ObjectClass:'))
                for m in missing_morphotypes:
                    self.stdout.write(f'  - {m}')
            else:
                self.stdout.write(self.style.SUCCESS(f'  OK: all {len(morphotype_strings)} morphotype(s) resolved to ObjectClass entries.'))

        self.stdout.write('\nObject class DB validation:')
        object_class_strings = {
            d['object_class'] for d in verbose_details if d.get('object_class')
        }
        if not object_class_strings:
            self.stdout.write('  No object classes referenced in TAXA_MAP.')
        else:
            missing_object_classes = []
            wrong_category = []
            for oc in sorted(object_class_strings):
                if not self._find_object_class(oc):
                    # check whether it accidentally exists as a morphotype
                    if self._find_morphotype(oc):
                        wrong_category.append(oc)
                    else:
                        missing_object_classes.append(oc)
            if wrong_category:
                self.stdout.write(self.style.ERROR(f'  WRONG CATEGORY ({len(wrong_category)}) — these exist as morphotype, not object_class:'))
                for oc in wrong_category:
                    self.stdout.write(f'  - {oc}')
            if missing_object_classes:
                self.stdout.write(self.style.ERROR(f'  MISSING ({len(missing_object_classes)}) object classes not found in ObjectClass:'))
                for oc in missing_object_classes:
                    self.stdout.write(f'  - {oc}')
            if not wrong_category and not missing_object_classes:
                self.stdout.write(self.style.SUCCESS(f'  OK: all {len(object_class_strings)} object class(es) resolved to ObjectClass entries.'))

        cycle_entries = self._find_relation_cycles(raw_branches_by_id, relations_by_parent)
        self.stdout.write('\nRelation cycle check:')
        if not cycle_entries:
            self.stdout.write(self.style.SUCCESS('  No cycles found in be_tree_branch_relation.'))
        else:
            def _node_label(nid):
                name = (raw_branches_by_id.get(nid, {}).get('title') or '').strip()
                return f'{name} ({nid})' if name else str(nid)

            for cycle in cycle_entries:
                cycle_path = ' -> '.join(_node_label(nid) for nid in cycle['path'])
                parent_label = _node_label(cycle['parent'])
                child_label = _node_label(cycle['child'])
                self.stdout.write(
                    self.style.ERROR(
                        f'  - cycle edge {parent_label} -> {child_label}; path: {cycle_path}'
                    )
                )

        root_be_id = self._find_root(raw_branches_by_id)
        skipped_relations = self._collect_skipped_relations_for_import(
            root_be_id, raw_branches_by_id, relations_by_parent
        )
        self.stdout.write('\nSkipped relations in import traversal:')
        if not skipped_relations:
            self.stdout.write(self.style.SUCCESS('  No relations would be skipped.'))
        else:
            for relation in skipped_relations:
                message = (
                    f'  - {relation["parent"]} ("{relation["parent_name"]}") -> '
                    f'{relation["child"]} ("{relation["child_name"]}", type={relation["child_node_type"]}): '
                    f'{relation["reason"]}'
                )
                if relation.get('earlier_parent') is not None:
                    message = (
                        f'{message}; earlier parent: {relation["earlier_parent"]} '
                        f'("{relation["earlier_parent_name"]}")'
                    )
                self.stdout.write(
                    self.style.WARNING(
                        message
                    )
                )

        name_max_length = TEXT_LENGTH_RESTRICTIONS['MetaNode']['name']
        overlength_entries = []

        for branch in raw_branches:
            branch_title = branch.get('title') or ''
            if len(branch_title) > name_max_length:
                overlength_entries.append({
                    'entry_type': 'branch',
                    'identifier': branch['id'],
                    'value': branch_title,
                })

        for species in species_rows:
            display_name = species.get('display_name') or species.get('sciencename') or 'Unknown'
            if len(display_name) > name_max_length:
                overlength_entries.append({
                    'entry_type': 'species',
                    'identifier': species.get('sciencename') or species.get('branch_id'),
                    'value': display_name,
                })

        self.stdout.write(f'\nOverlength names check (max {name_max_length} chars):')
        if not overlength_entries:
            self.stdout.write(self.style.SUCCESS('  No overlength names found.'))
        else:
            seen = set()
            for entry in overlength_entries:
                dedupe_key = (entry['entry_type'], entry['identifier'], entry['value'])
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                self.stdout.write(
                    self.style.WARNING(
                        f'  - {entry["entry_type"]} {entry["identifier"]}: '
                        f'{len(entry["value"])} chars -> "{entry["value"]}"'
                    )
                )

        # Per-node image check: branch nodes get their images via
        # be_tree_branch_relation → be_tree_branch_relation_file → pd_file
        # (_SQL_NODE_IMAGES), while species get theirs directly from
        # bs.tree_branch_image.  List every node that has no image in the DB
        # and, when --image-base-url is provided, every DB-backed image that
        # is not reachable on the remote server.
        branches_with_db_image = [
            (bid,
             (raw_branches_by_id[bid].get('title') or '').strip() or str(bid),
             node_images[bid]['filename'])
            for bid in sorted(raw_branches_by_id)
            if bid in node_images
        ]
        branches_without_db_image = [
            (bid, (raw_branches_by_id[bid].get('title') or '').strip() or str(bid))
            for bid in sorted(raw_branches_by_id)
            if bid not in node_images
        ]
        species_with_db_image = [sp for sp in species_rows if sp.get('image_filename')]
        # Deduplicate by sciencename: image_filename comes from be_species so
        # every occurrence of the same species has the same value (or none).
        species_without_db_image = sorted({
            sp.get('sciencename') or str(sp.get('branch_id'))
            for sp in species_rows
            if not sp.get('image_filename')
        })

        total_branches = len(raw_branches_by_id)
        self.stdout.write('\nPer-node image check:')
        self.stdout.write(
            f'  Branch nodes with image in DB   : {len(branches_with_db_image)}/{total_branches}'
        )
        self.stdout.write(
            f'  Branch nodes without image in DB: {len(branches_without_db_image)}/{total_branches}'
        )
        for bid, title in branches_without_db_image:
            self.stdout.write(self.style.WARNING(f'    no image  branch {bid} "{title}"'))
        self.stdout.write(
            f'  Species with image in DB   : {len(species_with_db_image)}/{len(species_rows)}'
        )
        self.stdout.write(
            f'  Species without image in DB: {len(species_without_db_image)} unique sciencename(s)'
        )
        for name in species_without_db_image:
            self.stdout.write(self.style.WARNING(f'    no image  species "{name}"'))

        if not image_base_url:
            self.stdout.write('  Remote check skipped — provide --image-base-url to enable.')
        else:
            url_ok_cache: dict = {}
            remote_missing = []
            total_unique_remote_images = len({
                filename
                for _, _, filename in branches_with_db_image
            } | {
                sp['image_filename']
                for sp in species_with_db_image
            })
            checked_remote_images = 0

            for bid, title, filename in branches_with_db_image:
                if filename not in url_ok_cache:
                    checked_remote_images += 1
                    self.stdout.write(
                        f'  Checking remote image {checked_remote_images}/{total_unique_remote_images}: {filename}'
                    )
                    url_ok_cache[filename], _ = self._check_image_url(image_base_url, filename)
                    time.sleep(0.5)
                if not url_ok_cache[filename]:
                    remote_missing.append(('branch', f'{bid} "{title}"', filename))

            for sp in species_with_db_image:
                filename = sp['image_filename']
                if filename not in url_ok_cache:
                    checked_remote_images += 1
                    self.stdout.write(
                        f'  Checking remote image {checked_remote_images}/{total_unique_remote_images}: {filename}'
                    )
                    url_ok_cache[filename], _ = self._check_image_url(image_base_url, filename)
                    time.sleep(0.5)
                if not url_ok_cache[filename]:
                    name = sp.get('display_name') or sp.get('sciencename') or str(sp.get('branch_id'))
                    remote_missing.append(('species', name, filename))

            if remote_missing:
                self.stdout.write(self.style.ERROR(
                    f'\n  Remote check: {len(remote_missing)} node(s) have a DB image '
                    f'not reachable at {image_base_url}:'
                ))
                for node_type, identifier, filename in remote_missing:
                    self.stdout.write(self.style.ERROR(
                        f'    not reachable  {node_type} {identifier}: {filename}'
                    ))
            else:
                self.stdout.write(self.style.SUCCESS(
                    f'\n  Remote check: all {len(url_ok_cache)} unique image URL(s) are reachable.'
                ))

        # Build species-by-branch lookup (same logic as the actual import)
        species_by_branch_dr = defaultdict(list)
        for row in species_rows:
            species_by_branch_dr[row['branch_id']].append(row)

        duplicate_parents = []
        for parent_id, child_ids in relations_by_parent.items():
            parent_data = raw_branches_by_id.get(parent_id)
            parent_name = (parent_data.get('title') or str(parent_id)) if parent_data else str(parent_id)

            # Collect all child names for this parent
            child_names = []
            for child_id in child_ids:
                child_data = raw_branches_by_id.get(child_id)
                if child_data:
                    child_names.append(child_data.get('title') or str(child_id))
            for sp in species_by_branch_dr.get(parent_id, []):
                child_names.append(
                    sp.get('display_name') or sp.get('sciencename') or str(sp.get('branch_id'))
                )

            seen_names = {}
            for name in child_names:
                seen_names.setdefault(name, 0)
                seen_names[name] += 1

            dupes = {name: count for name, count in seen_names.items() if count > 1}
            if dupes:
                duplicate_parents.append({
                    'parent_id': parent_id,
                    'parent_name': parent_name,
                    'dupes': dupes,
                })

        self.stdout.write('\nDuplicate children check (same name under one parent):')
        if not duplicate_parents:
            self.stdout.write(self.style.SUCCESS('  No duplicate child names found.'))
        else:
            for entry in duplicate_parents:
                self.stdout.write(
                    self.style.WARNING(
                        f'  - parent {entry["parent_id"]} ("{entry["parent_name"]}"): '
                        + ', '.join(
                            f'"{name}" × {count}'
                            for name, count in sorted(entry['dupes'].items())
                        )
                    )
                )

        if guide_id is not None:
            self._dry_run_fix_preview(guide_id, species_rows)

    def _dry_run_fix_preview(self, guide_id, species_rows):
        """Show which DTAI statement fixes would be applied in a re-run."""
        self.stdout.write('\nStatement fix preview (--guide-id provided):')
        self.stdout.write('=' * 50)

        try:
            ng = NatureGuide.objects.get(pk=guide_id)
        except NatureGuide.DoesNotExist:
            self.stdout.write(self.style.ERROR(f'  NatureGuide pk={guide_id} not found.'))
            return

        self.stdout.write(f'  Guide: "{ng}" (pk={ng.pk})')

        would_fix = []
        already_ok = 0
        would_create = 0

        for sp in species_rows:
            base_display_name = sp.get('display_name') or sp.get('sciencename') or 'Unknown'
            display_name = self._truncate_text(
                base_display_name,
                TEXT_LENGTH_RESTRICTIONS['MetaNode']['name'],
                f'species "{sp.get("sciencename") or "unknown"}" display_name',
            )
            expected = sp.get('statement') or display_name

            existing_mfs = MatrixFilterSpace.objects.filter(
                matrix_filter__meta_node__nature_guide=ng,
                additional_information__be_branch_id=sp['branch_id'],
                additional_information__be_position=sp['position'],
            ).first()

            if existing_mfs is None:
                would_create += 1
            elif existing_mfs.encoded_space != expected:
                would_fix.append({
                    'display_name': display_name,
                    'current': existing_mfs.encoded_space,
                    'expected': expected,
                })
            else:
                already_ok += 1

        if would_fix:
            self.stdout.write(
                self.style.WARNING(f'\n  Would fix {len(would_fix)} statement(s):')
            )
            for entry in would_fix:
                self.stdout.write(
                    f'  - "{entry["display_name"]}"\n'
                    f'      current : "{entry["current"]}"\n'
                    f'      expected: "{entry["expected"]}"'
                )
        else:
            self.stdout.write(self.style.SUCCESS('\n  No statement fixes needed.'))

        self.stdout.write(f'\n  Summary:')
        self.stdout.write(f'    {already_ok} statement(s) already correct')
        self.stdout.write(f'    {len(would_fix)} statement(s) would be fixed')
        if would_create:
            self.stdout.write(
                self.style.WARNING(
                    f'    {would_create} species node(s) not yet in the guide (would be created)'
                )
            )

    # ------------------------------------------------------------------

    def _fix_image_licences(self, be_conn, lang, guide_id, user):
        """Update ContentLicenceRegistry entries for all images in an already-imported guide."""
        try:
            ng = NatureGuide.objects.get(pk=guide_id)
        except NatureGuide.DoesNotExist:
            raise CommandError(f'No NatureGuide with pk={guide_id}')

        self.stdout.write(f'Fixing licences in "{ng}" (pk={ng.pk}) …')

        cur = be_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

        cur.execute(_SQL_NODE_IMAGES)
        branch_license_by_be_id = {row['branch_id']: row['license_id'] for row in cur.fetchall()}

        cur.execute(_SQL_SPECIES, {'lang': lang})
        # Key matches what was stored in additional_information at import time.
        species_license_by_key = {
            (row['branch_id'], row['position']): row['image_license_id']
            for row in cur.fetchall()
        }

        cur.close()

        fixed = 0
        no_image = 0
        unknown_id = 0

        # --- branch nodes ---
        branch_spaces = MatrixFilterSpace.objects.filter(
            matrix_filter__meta_node__nature_guide=ng,
            additional_information__has_key='be_id',
        )
        for mfs in branch_spaces:
            be_id = mfs.additional_information.get('be_id')
            content_image = mfs.image()
            if not content_image:
                no_image += 1
                continue

            license_id = branch_license_by_be_id.get(be_id)
            if license_id not in LICENCE_MAP and license_id is not None:
                self.stdout.write(
                    self.style.WARNING(f'  Unknown license_id={license_id} for be_id={be_id}')
                )
                unknown_id += 1

            short_name, version = LICENCE_MAP.get(license_id, (self._licence, self._licence_version))
            try:
                ContentLicenceRegistry.objects.register(
                    content_image.image_store, 'source_image', user, short_name, version
                )
                fixed += 1
                self.stdout.write(f'  ~ branch be_id={be_id}: {short_name} {version}')
            except Exception as exc:
                self.stdout.write(self.style.WARNING(f'  Could not fix be_id={be_id}: {exc}'))

        # --- species (result) nodes ---
        species_spaces = MatrixFilterSpace.objects.filter(
            matrix_filter__meta_node__nature_guide=ng,
            additional_information__has_key='be_branch_id',
        )
        for mfs in species_spaces:
            be_branch_id = mfs.additional_information.get('be_branch_id')
            be_position = mfs.additional_information.get('be_position')
            content_image = mfs.image()
            if not content_image:
                no_image += 1
                continue

            license_id = species_license_by_key.get((be_branch_id, be_position))
            if license_id not in LICENCE_MAP and license_id is not None:
                self.stdout.write(
                    self.style.WARNING(
                        f'  Unknown license_id={license_id} for '
                        f'be_branch_id={be_branch_id} pos={be_position}'
                    )
                )
                unknown_id += 1

            short_name, version = LICENCE_MAP.get(license_id, (self._licence, self._licence_version))
            try:
                ContentLicenceRegistry.objects.register(
                    content_image.image_store, 'source_image', user, short_name, version
                )
                fixed += 1
                self.stdout.write(
                    f'  ~ species be_branch_id={be_branch_id} pos={be_position}: {short_name} {version}'
                )
            except Exception as exc:
                self.stdout.write(
                    self.style.WARNING(
                        f'  Could not fix be_branch_id={be_branch_id} pos={be_position}: {exc}'
                    )
                )

        self.stdout.write(
            f'\nSummary: {fixed} licence(s) fixed, '
            f'{no_image} space(s) without image skipped, '
            f'{unknown_id} unknown licence id(s).'
        )

    # ------------------------------------------------------------------

    def _check_image_url(self, base_url, filename):
        """
        Check whether base_url/filename is reachable.  When the filename has no
        extension, also try common image extensions so that extension-less DB
        entries still resolve.  Tries HEAD first; falls back to a streaming GET
        (body never downloaded) when the server returns 405 Method Not Allowed.
        Retries on 429 Too Many Requests (honouring Retry-After).  Connection
        errors (e.g. TCP timeout) are reported immediately without retrying.
        Returns (accessible: bool, resolved_url: str | None).
        """
        candidates = [filename]
        if not os.path.splitext(filename)[1]:
            candidates += [filename + ext for ext in _IMAGE_EXTENSIONS]

        for candidate in candidates:
            url = f'{base_url}/{_url_encode_filename(candidate)}'
            for attempt in range(3):
                try:
                    resp = self._http.head(url, timeout=self._image_check_timeout, allow_redirects=True)
                    if resp.status_code == 405:
                        # Server does not support HEAD; fall back to a streaming GET.
                        # stream=True means the body is never downloaded regardless of file size.
                        resp = self._http.get(
                            url,
                            timeout=self._image_check_timeout,
                            allow_redirects=True,
                            stream=True,
                        )
                        resp.close()
                    if resp.status_code == 429:
                        wait = self._get_retry_wait_seconds(resp.headers.get('Retry-After'), attempt)
                        self.stdout.write(f'    Rate-limited; waiting {wait}s before retry…')
                        time.sleep(wait)
                        continue
                    if resp.status_code < 400:
                        return True, url
                    break  # definitive non-429 HTTP error; don't retry
                except requests.RequestException as exc:
                    # For a reachability check, a connection error means the URL
                    # is not accessible — no point retrying a TCP timeout.
                    self.stdout.write(
                        self.style.WARNING(f'    Connection error; url={url}: {exc}')
                    )
                    break

        return False, None

    def _get_retry_wait_seconds(self, retry_after_header, attempt):
        fallback_wait = min(10 * (attempt + 1), self._image_check_max_retry_wait)
        if not retry_after_header:
            return fallback_wait

        parsed_wait = None
        try:
            parsed_wait = int(float(retry_after_header))
        except (TypeError, ValueError):
            retry_after_dt = parsedate_to_datetime(retry_after_header)
            if retry_after_dt is not None:
                if retry_after_dt.tzinfo is None:
                    retry_after_dt = retry_after_dt.replace(tzinfo=timezone.utc)
                parsed_wait = int((retry_after_dt - datetime.now(timezone.utc)).total_seconds())

        if parsed_wait is None:
            return fallback_wait

        if parsed_wait < 0:
            return 0
        return min(parsed_wait, self._image_check_max_retry_wait)

    @staticmethod
    def _find_relation_cycles(raw_branches_by_id, relations_by_parent):
        colors = {}
        cycle_entries = []
        seen_cycles = set()

        for start_node in raw_branches_by_id.keys():
            if colors.get(start_node, 0) != 0:
                continue

            colors[start_node] = 1
            path = [start_node]
            path_index = {start_node: 0}
            stack = [(start_node, iter(relations_by_parent.get(start_node, [])))]

            while stack:
                current_node, child_iterator = stack[-1]
                try:
                    child_node = next(child_iterator)
                except StopIteration:
                    colors[current_node] = 2
                    stack.pop()
                    path_index.pop(current_node, None)
                    path.pop()
                    continue

                if child_node not in raw_branches_by_id:
                    continue

                child_color = colors.get(child_node, 0)
                if child_color == 0:
                    colors[child_node] = 1
                    path.append(child_node)
                    path_index[child_node] = len(path) - 1
                    stack.append((child_node, iter(relations_by_parent.get(child_node, []))))
                elif child_color == 1:
                    cycle_path = tuple(path[path_index[child_node]:] + [child_node])
                    if cycle_path in seen_cycles:
                        continue
                    seen_cycles.add(cycle_path)
                    cycle_entries.append({
                        'parent': current_node,
                        'child': child_node,
                        'path': list(cycle_path),
                    })

        return cycle_entries

    @staticmethod
    def _collect_skipped_relations_for_import(root_be_id, raw_branches_by_id, relations_by_parent):
        skipped_relations = []
        branch_nodes_by_be_id = {root_be_id}
        first_parent_by_child = {}
        queue = deque([(root_be_id, {root_be_id})])

        while queue:
            parent_be_id, ancestry = queue.popleft()
            for child_be_id in relations_by_parent.get(parent_be_id, []):
                parent_name = (raw_branches_by_id.get(parent_be_id, {}).get('title') or '').strip() or str(parent_be_id)
                if child_be_id not in raw_branches_by_id:
                    skipped_relations.append({
                        'parent': parent_be_id,
                        'parent_name': parent_name,
                        'child': child_be_id,
                        'child_name': 'missing branch',
                        'child_node_type': 'unknown',
                        'reason': 'branch_id missing in branches table',
                    })
                    continue
                child_name = (raw_branches_by_id.get(child_be_id, {}).get('title') or '').strip() or str(child_be_id)
                if child_be_id in ancestry:
                    skipped_relations.append({
                        'parent': parent_be_id,
                        'parent_name': parent_name,
                        'child': child_be_id,
                        'child_name': child_name,
                        'child_node_type': 'node',
                        'reason': 'cycle edge',
                    })
                    continue
                if child_be_id in branch_nodes_by_be_id:
                    earlier_parent = first_parent_by_child.get(child_be_id)
                    earlier_parent_name = (
                        (raw_branches_by_id.get(earlier_parent, {}).get('title') or '').strip() or str(earlier_parent)
                    ) if earlier_parent is not None else None
                    skipped_relations.append({
                        'parent': parent_be_id,
                        'parent_name': parent_name,
                        'child': child_be_id,
                        'child_name': child_name,
                        'child_node_type': 'node',
                        'reason': 'reused branch (already attached to earlier parent)',
                        'earlier_parent': earlier_parent,
                        'earlier_parent_name': earlier_parent_name,
                    })
                    continue

                branch_nodes_by_be_id.add(child_be_id)
                first_parent_by_child[child_be_id] = parent_be_id
                queue.append((child_be_id, ancestry | {child_be_id}))

        return skipped_relations

    @staticmethod
    def _format_map_extras(resolution):
        parts = []
        if resolution.get('morphotype'):
            parts.append(f'morphotype: {resolution["morphotype"]}')
        if resolution.get('object_class'):
            parts.append(f'object_class: {resolution["object_class"]}')
        return ('  [' + ', '.join(parts) + ']') if parts else ''

    # ------------------------------------------------------------------

    def _verify_images(self, ng, node_images, species_by_branch):
        """
        Post-import sanity check: for every MatrixFilterSpace in this guide, call
        mfs.image() and confirm that spaces which had a source image in the legacy
        DB actually have one attached.  Prints a summary and lists any gaps.
        """
        self.stdout.write('\n--- Image verification ---')
        self.stdout.write(
            f'  Attempted: {self._images_attempted}  |  '
            f'Newly attached: {self._images_attached}'
        )

        mfs_ct = ContentType.objects.get_for_model(MatrixFilterSpace)
        all_spaces = MatrixFilterSpace.objects.filter(
            matrix_filter__meta_node__nature_guide=ng
        ).select_related('matrix_filter__meta_node')

        # branch spaces: keyed by encoded_space (= statement text); we stored be_id
        # in additional_information during creation — look it up to cross-reference.
        spaces_with_image = 0
        spaces_without_image = 0
        missing = []

        for mfs in all_spaces:
            has_image = mfs.image() is not None
            if has_image:
                spaces_with_image += 1
            else:
                spaces_without_image += 1
                # Determine whether a source image existed in the legacy DB for this space.
                be_id = (mfs.additional_information or {}).get('be_id')
                be_branch_id = (mfs.additional_information or {}).get('be_branch_id')
                if be_id is not None and be_id in node_images:
                    missing.append(
                        f'  branch space "{mfs.encoded_space}" '
                        f'(be_id={be_id}, mfs_pk={mfs.pk}): '
                        f'legacy file={node_images[be_id]["filename"]}'
                    )
                elif be_branch_id is not None:
                    sp_pos = (mfs.additional_information or {}).get('be_position')
                    sp_list = species_by_branch.get(be_branch_id, [])
                    sp = next(
                        (s for s in sp_list
                         if s.get('position') == sp_pos and s.get('image_filename')),
                        None,
                    )
                    if sp:
                        missing.append(
                            f'  species space "{mfs.encoded_space}" '
                            f'(be_branch_id={be_branch_id}, pos={sp_pos}, mfs_pk={mfs.pk}): '
                            f'legacy file={sp["image_filename"]}'
                        )

        total = spaces_with_image + spaces_without_image
        self.stdout.write(
            f'  Spaces with image : {spaces_with_image}/{total}'
        )
        self.stdout.write(
            f'  Spaces without image: {spaces_without_image}/{total}'
        )

        if missing:
            self.stdout.write(self.style.ERROR(
                f'\n  {len(missing)} space(s) have a legacy image but no ContentImage attached:'
            ))
            for line in missing:
                self.stdout.write(self.style.ERROR(line))
        else:
            self.stdout.write(self.style.SUCCESS(
                '  All spaces that had a legacy image have one attached.'
            ))

    # ------------------------------------------------------------------

    def _attach_image(self, base_url, filename, user, content_obj,
                       license_id=None, copyrightowner=None, author=None, sourceurl=None):
        if self._no_images:
            return

        url = f'{base_url}/{_url_encode_filename(filename)}'
        try:
            resp = self._http.get(url, timeout=30)
            resp.raise_for_status()
        except requests.RequestException as exc:
            self.stdout.write(self.style.WARNING(f'    Could not fetch {url}: {exc}'))
            return

        data = resp.content
        md5 = hashlib.md5(data).hexdigest()

        # Reuse an existing ImageStore entry if this file was already imported
        image_store = ImageStore.objects.filter(md5=md5, uploaded_by=user).first()
        if not image_store:
            ext = os.path.splitext(filename)[-1] or '.jpg'
            image_store = ImageStore(uploaded_by=user, md5=md5)
            # md5 must be set before source_image.save so upload_to path is computed correctly
            image_store.source_image.save(f'{md5}{ext}', ContentFile(data), save=False)
            image_store.save()

        self._images_attempted += 1
        content_type = ContentType.objects.get_for_model(content_obj.__class__)
        _, created = ContentImage.objects.get_or_create(
            image_store=image_store,
            content_type=content_type,
            object_id=content_obj.pk,
        )
        if created:
            self._images_attached += 1

        creator_name = author or user.get_full_name() or user.username
        short_name, version = LICENCE_MAP.get(
            license_id, (self._licence, self._licence_version)
        )
        try:
            ContentLicenceRegistry.objects.register(
                image_store,
                'source_image',
                user,
                short_name,
                version,
                creator_name=creator_name,
                source_link=sourceurl or None,
            )
        except Exception as exc:
            self.stdout.write(self.style.WARNING(f'    Could not register licence for {filename}: {exc}'))

    # ------------------------------------------------------------------

    @staticmethod
    def _find_root(branches):
        roots = [b_id for b_id, b in branches.items() if b.get('isentrypoint')]
        if not roots:
            raise CommandError('No entry-point branch found (isentrypoint=true)')
        if len(roots) > 1:
            raise CommandError(f'Multiple entry-point branches found: {roots}')
        return roots[0]

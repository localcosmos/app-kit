from django_tenants.test.cases import TenantTestCase

from app_kit.appbuilder import AppReleaseBuilder
from app_kit.appbuilder.JSONBuilders.GenericFormJSONBuilder import GenericFormJSONBuilder
from app_kit.features.generic_forms.models import (
    GenericField,
    GenericFieldToGenericForm,
    GenericForm,
)
from app_kit.features.object_classes.tests.test_models import WithObjectClasses
from app_kit.tests.common import test_settings

from taxonomy.lazy import LazyTaxon
from taxonomy.models import TaxonomyModelRouter


class TestGenericFormJSONBuilder(WithObjectClasses, TenantTestCase):

    def _add_field(self, generic_form, field_class, role):
        generic_field = GenericField(
            field_class=field_class,
            render_as='{0}Widget'.format(role.title().replace('_', '')),
            role=role,
            label=role.replace('_', ' ').title(),
        )
        generic_field.save(generic_form)
        GenericFieldToGenericForm.objects.create(
            generic_form=generic_form,
            generic_field=generic_field,
            position=GenericFieldToGenericForm.objects.filter(
                generic_form=generic_form
            ).count(),
        )

    @test_settings
    def test_taxon_extension_choices_are_embedded_in_fields(self):
        generic_form_link = self.create_generic_content(GenericForm, self.meta_app)
        generic_form = generic_form_link.generic_content

        self._add_field(generic_form, 'MorphotypeField', 'morphotype')
        self._add_field(generic_form, 'ObjectClassField', 'object_class')

        universal_morphotype = self.create_morphotype('universal morphotype')
        restricted_object_class = self.create_object_class('restricted class')
        self.create_object_class('universal class')

        models = TaxonomyModelRouter('taxonomy.sources.col')
        taxon = LazyTaxon(
            instance=models.TaxonTreeModel.objects.get(taxon_latname='Lacerta agilis')
        )
        self.create_object_class_taxon(restricted_object_class, taxon)

        release_builder = AppReleaseBuilder(self.meta_app)
        release_builder.build_features = {}
        generic_form_json = GenericFormJSONBuilder(
            release_builder,
            generic_form_link,
        ).build()
        fields = {
            field['fieldClass']: field
            for field in generic_form_json['fields']
        }

        morphotype = fields['MorphotypeField']['definition']
        self.assertIn(
            universal_morphotype.scientific_name,
            morphotype['choiceSet']['universalClasses'],
        )
        self.assertIn(
            [universal_morphotype.scientific_name, universal_morphotype.name],
            morphotype['choices'],
        )
        self.assertNotIn(
            restricted_object_class.scientific_name,
            morphotype['choiceSet']['classes'],
        )

        object_class = fields['ObjectClassField']['definition']
        self.assertIn(
            restricted_object_class.scientific_name,
            object_class['choiceSet']['taxonMap'][taxon.taxon_source][taxon.taxon_nuid],
        )
        self.assertEqual(
            set(object_class['choiceSet']['classes']),
            {
                restricted_object_class.scientific_name,
                'universal_class',
            },
        )

    @test_settings
    def test_object_class_changes_bump_dependent_form_version(self):
        generic_form_link = self.create_generic_content(GenericForm, self.meta_app)
        generic_form = generic_form_link.generic_content
        self._add_field(generic_form, 'MorphotypeField', 'morphotype')
        object_class = self.create_morphotype('versioned morphotype')

        generic_form.save(set_published_version=True)
        self.object_classes.save(set_published_version=True)

        object_class.name = 'Renamed morphotype'
        object_class.save()

        generic_form.refresh_from_db()
        self.object_classes.refresh_from_db()
        self.assertEqual(generic_form.current_version, 2)
        self.assertEqual(self.object_classes.current_version, 2)

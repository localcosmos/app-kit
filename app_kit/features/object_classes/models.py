'''
    OBJECT CLASSES FEATURE
    - object classes are not taxa themselves
    - each object class has a primary taxon
    - additional taxa can be attached via a mapping table
'''
from django.db import models
from django.utils.translation import gettext_lazy as _

OBJECT_CLASS_CATEGORIES = (
    ('object_class', _('Object class')),
    ('morphotype', _('Morphotype')),
)

from app_kit.generic import GenericContent

from localcosmos_server.taxonomy.generic import ModelWithRequiredTaxon

from taxonomy.lazy import LazyTaxonList


class ObjectClassManager(models.Manager):

    def create(self, object_classes, name, scientific_name, **extra_fields):


        instance = self.model(
            object_classes=object_classes,
            name=name,
            scientific_name=scientific_name,
            **extra_fields,
        )
        instance.save()
        return instance


class ObjectClasses(GenericContent):

    zip_import_supported = False

    def bump_dependent_form_versions(self):
        from django.contrib.contenttypes.models import ContentType

        from app_kit.features.generic_forms.models import (
            GenericFieldToGenericForm,
            GenericForm,
        )
        from app_kit.models import MetaAppGenericContent

        self.check_version()

        object_classes_type = ContentType.objects.get_for_model(ObjectClasses)
        app_ids = MetaAppGenericContent.objects.filter(
            content_type=object_classes_type,
            object_id=self.pk,
        ).values_list('meta_app_id', flat=True)

        generic_form_type = ContentType.objects.get_for_model(GenericForm)
        generic_form_links = MetaAppGenericContent.objects.filter(
            meta_app_id__in=app_ids,
            content_type=generic_form_type,
        )

        generic_form_ids = GenericFieldToGenericForm.objects.filter(
            generic_form_id__in=generic_form_links.values_list('object_id', flat=True),
            generic_field__role__in=('morphotype', 'object_class'),
        ).values_list('generic_form_id', flat=True)

        for generic_form in GenericForm.objects.filter(pk__in=generic_form_ids).distinct():
            generic_form.check_version()

    def taxa(self):
        queryset = ObjectClassTaxon.objects.filter(object_class__object_classes=self)
        return LazyTaxonList(queryset)

    def higher_taxa(self):
        queryset = ObjectClassTaxon.objects.filter(
            object_class__object_classes=self,
            taxon_include_descendants=True,
        )
        return LazyTaxonList(queryset)
    
    def get_primary_localization(self, meta_app):
        locale = super().get_primary_localization(meta_app)
        
        all_object_classes = ObjectClass.objects.filter(object_classes=self)
        
        for obj_class in all_object_classes:
            
            name = obj_class.name
            description = obj_class.description
            
            locale[obj_class.scientific_name] = obj_class.name
            locale[name] = name
            
            if description:
                locale[description] = description
        return locale
        

    class Meta:
        verbose_name = _('Morphotypes and Object classes')
        verbose_name_plural = _('Morphotypes and Object classes')


FeatureModel = ObjectClasses


class ObjectClass(models.Model):

    objects = ObjectClassManager()

    object_classes = models.ForeignKey(ObjectClasses, on_delete=models.CASCADE, related_name='entries')
    name = models.CharField(max_length=255)
    scientific_name = models.CharField(max_length=100) # language independent identifier for the object class
    description = models.TextField(null=True, blank=True)
    category = models.CharField(max_length=50, choices=OBJECT_CLASS_CATEGORIES, default='object_class')
    
    @property
    def taxa(self):
        queryset = ObjectClassTaxon.objects.filter(object_class=self)
        return queryset
    
    def is_taxon_compatible(self, taxon):
        valid_nuids = taxon.ancestor_nuids + [taxon.taxon_nuid]
        
        # no restriction means: compatible with all taxa
        if self.taxa.exists() is False:
            return True
                    
            
        is_compatible_taxon = self.taxa.filter(
            taxon_source=taxon.taxon_source,
            taxon_nuid__in=valid_nuids,
        ).exists()
        
        return is_compatible_taxon

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.object_classes.bump_dependent_form_versions()

    def delete(self, *args, **kwargs):
        object_classes = self.object_classes
        result = super().delete(*args, **kwargs)
        object_classes.bump_dependent_form_versions()
        return result


    def __str__(self):
        return self.name

    class Meta:
        verbose_name = _('Object class entry')
        verbose_name_plural = _('Object class entries')
        ordering = ['name']
        unique_together = ('object_classes', 'scientific_name')


class ObjectClassTaxon(ModelWithRequiredTaxon):

    object_class = models.ForeignKey('ObjectClass', on_delete=models.CASCADE, related_name='taxon_mappings')

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.object_class.object_classes.bump_dependent_form_versions()

    def delete(self, *args, **kwargs):
        object_classes = self.object_class.object_classes
        result = super().delete(*args, **kwargs)
        object_classes.bump_dependent_form_versions()
        return result
    
    def __str__(self):
        return f"{self.object_class.name} - {self.taxon_latname}"

    class Meta:
        verbose_name = _('Object class taxon mapping')
        verbose_name_plural = _('Object class taxon mappings')
        ordering = ['taxon_latname']
        unique_together = ('object_class', 'name_uuid')
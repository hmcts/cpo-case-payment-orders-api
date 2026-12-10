package uk.gov.hmcts.reform.cpo.befta;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;

class BeftaRuntimeTest {

    // BEFTA supplies REST Assured at runtime; reflect its public API to test that exact classpath.
    @Test
    void shouldInitializeRestAssured() throws ReflectiveOperationException {
        Class<?> restAssured = Class.forName("io.restassured.RestAssured");
        assertNotNull(restAssured.getField("config").get(null));
    }

    @Test
    void shouldEvaluateJsonGPath() throws ReflectiveOperationException {
        Class<?> jsonPath = Class.forName("io.restassured.path.json.JsonPath");
        Object document = jsonPath.getMethod("from", String.class).invoke(null, "{\"values\":[1,2,3]}");
        assertEquals(6, jsonPath.getMethod("getInt", String.class).invoke(document, "values.sum()"));
    }

    @Test
    void shouldEvaluateXmlGPath() throws ReflectiveOperationException {
        Class<?> xmlPath = Class.forName("io.restassured.path.xml.XmlPath");
        Object document = xmlPath.getMethod("from", String.class).invoke(null, "<root><value>ok</value></root>");
        assertEquals("ok", xmlPath.getMethod("getString", String.class).invoke(document, "root.value"));
    }
}

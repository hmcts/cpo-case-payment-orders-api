package uk.gov.hmcts.reform.cpo.controllers;

import org.junit.jupiter.api.parallel.Isolated;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.test.web.servlet.MockMvc;
import tools.jackson.databind.ObjectMapper;
import uk.gov.hmcts.reform.cpo.BaseTest;
import uk.gov.hmcts.reform.cpo.payload.CreateCasePaymentOrderRequest;
import uk.gov.hmcts.reform.cpo.payload.UpdateCasePaymentOrderRequest;
import uk.gov.hmcts.reform.cpo.repository.CasePaymentOrdersJpaRepository;
import uk.gov.hmcts.reform.cpo.utils.CasePaymentOrderAuditUtils;
import uk.gov.hmcts.reform.cpo.utils.UIDService;

import java.time.Instant;
import java.time.ZoneOffset;
import java.util.TimeZone;
import java.util.UUID;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.http.MediaType.APPLICATION_JSON;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.put;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;
import static uk.gov.hmcts.reform.cpo.controllers.CasePaymentOrdersController.CASE_PAYMENT_ORDERS_PATH;

@Isolated("Changes the JVM default time zone")
class CasePaymentOrderTimestampIT extends BaseTest {

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @Autowired
    private UIDService uidService;

    @Autowired
    private CasePaymentOrdersJpaRepository repository;

    @Autowired
    private CasePaymentOrderAuditUtils auditUtils;

    @ParameterizedTest
    @ValueSource(strings = {"Pacific/Honolulu", "Asia/Tokyo"})
    void shouldWriteUtcTimestampsForCreateAndUpdate(String zone) throws Exception {
        TimeZone previous = TimeZone.getDefault();
        TimeZone.setDefault(TimeZone.getTimeZone(zone));
        try {
            Instant beforeCreate = Instant.now().minusSeconds(1);
            String caseId = uidService.generateUID();
            var create = new CreateCasePaymentOrderRequest(caseId, ACTION, RESPONSIBLE_PARTY, ORDER_REFERENCE_VALID);
            String createdBody = mockMvc.perform(post(CASE_PAYMENT_ORDERS_PATH)
                    .headers(createHttpHeaders(AUTHORISED_CRUD_SERVICE))
                    .contentType(APPLICATION_JSON)
                    .content(objectMapper.writeValueAsString(create)))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
            var created = objectMapper.readTree(createdBody);
            Instant createdTimestamp = Instant.parse(created.get("created_timestamp").asText());
            assertThat(createdTimestamp).isBetween(beforeCreate, Instant.now().plusSeconds(1));

            UUID id = UUID.fromString(created.get("id").asText());
            var update = new UpdateCasePaymentOrderRequest(id.toString(), caseId, "updated", RESPONSIBLE_PARTY,
                                                          ORDER_REFERENCE_VALID);
            Instant beforeUpdate = Instant.now().minusSeconds(1);
            String updatedBody = mockMvc.perform(put(CASE_PAYMENT_ORDERS_PATH)
                    .headers(createHttpHeaders(AUTHORISED_CRUD_SERVICE))
                    .contentType(APPLICATION_JSON)
                    .content(objectMapper.writeValueAsString(update)))
                .andExpect(status().isAccepted())
                .andReturn().getResponse().getContentAsString();
            Instant updatedTimestamp = Instant.parse(objectMapper.readTree(updatedBody)
                                                        .get("created_timestamp").asText());
            Instant afterUpdate = Instant.now().plusSeconds(1);
            assertThat(updatedTimestamp).isBetween(beforeUpdate, afterUpdate);
            assertThat(updatedTimestamp).isAfterOrEqualTo(createdTimestamp);
            assertThat(repository.findById(id).orElseThrow().getCreatedTimestamp().toInstant(ZoneOffset.UTC))
                .isBetween(beforeUpdate, afterUpdate);
            var revisions = auditUtils.getAuditRevisions(id);
            assertThat(revisions.get(revisions.size() - 1).getEntity().getCreatedTimestamp().toInstant(ZoneOffset.UTC))
                .isBetween(beforeUpdate, afterUpdate);
        } finally {
            TimeZone.setDefault(previous);
        }
    }
}

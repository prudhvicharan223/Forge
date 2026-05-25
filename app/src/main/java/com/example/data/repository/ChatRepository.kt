package com.example.data.repository

import com.example.BuildConfig
import com.example.data.local.ChatMessageDao
import com.example.data.model.ChatMessage
import com.example.data.remote.Content
import com.example.data.remote.GeminiRequest
import com.example.data.remote.Part
import com.example.data.remote.RetrofitClient
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first

class ChatRepository(private val chatMessageDao: ChatMessageDao) {

    fun getMessages(sessionId: String): Flow<List<ChatMessage>> =
        chatMessageDao.getMessagesForSession(sessionId)

    suspend fun saveMessage(message: ChatMessage): Long {
        return chatMessageDao.insertMessage(message)
    }

    suspend fun clearSession(sessionId: String) {
        chatMessageDao.deleteMessagesForSession(sessionId)
    }

    suspend fun deleteMessage(id: Long) {
        chatMessageDao.deleteMessageById(id)
    }

    suspend fun generateBotResponse(
        sessionId: String,
        systemPrompt: String
    ): String {
        val apiKey = BuildConfig.GEMINI_API_KEY
        if (apiKey.isBlank() || apiKey == "MY_GEMINI_API_KEY") {
            throw IllegalStateException("API Key is missing! Please configure GEMINI_API_KEY in the Secrets panel in AI Studio.")
        }

        // Fetch recent messages for conversational context (max 16)
        val allHistory = chatMessageDao.getMessagesForSession(sessionId).first()
        val recentHistory = allHistory.takeLast(16)

        // Map Room ChatMessage to Gemini API Content
        val apiContents = recentHistory.map { msg ->
            val mappedRole = when (msg.sender) {
                "user" -> "user"
                else -> "model"
            }
            Content(
                role = mappedRole,
                parts = listOf(Part(text = msg.text))
            )
        }

        val request = GeminiRequest(
            contents = apiContents,
            systemInstruction = Content(
                parts = listOf(Part(text = systemPrompt))
            )
        )

        val response = RetrofitClient.service.generateContent(apiKey, request)
        val responseText = response.candidates?.firstOrNull()?.content?.parts?.firstOrNull()?.text
         
        if (responseText.isNullOrBlank()) {
            throw Exception("The model returned an empty response. Please try again.")
        }
        
        return responseText
    }
}
